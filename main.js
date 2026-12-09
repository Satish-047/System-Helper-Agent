const { app, BrowserWindow, ipcMain, Notification } = require("electron");
const { randomBytes } = require("node:crypto");
const { execFile, spawn } = require("child_process");
const path = require("path");

function projectRoot() {
  if (app.isPackaged) {
    return path.join(process.resourcesPath, "app.asar.unpacked");
  }
  return __dirname;
}

function pythonPath() {
  if (app.isPackaged && process.platform === "win32") {
    // The Windows build ships a standalone Python, not a virtual environment.
    return path.join(process.resourcesPath, "python", "python.exe");
  }
  const root = app.isPackaged ? path.join(process.resourcesPath, "venv") : path.join(__dirname, ".venv");
  return process.platform === "win32"
    ? path.join(root, "Scripts", "python.exe")
    : path.join(root, "bin", "python");
}

let mainWindow;
let apiProcess;
let apiBase;
let apiToken;
let apiStopped = null;

function startApi() {
  return new Promise((resolve, reject) => {
    const root = projectRoot();
    const token = randomBytes(32).toString("hex");
    const env = {
      ...process.env,
      SYSTEM_HELPER_REPAIR: process.env.SYSTEM_HELPER_REPAIR || "1",
      SYSTEM_HELPER_API_TOKEN: token,
    };
    if (app.isPackaged) {
      env.SYSTEM_HELPER_HOME = app.getPath("userData");
    }
    const child = spawn(pythonPath(), [path.join(root, "backend", "api.py")], {
      cwd: root,
      env,
      windowsHide: true,
    });
    apiProcess = child;
    let buffer = "";
    let stderr = "";
    let settled = false;
    const timer = setTimeout(() => {
      if (!settled) {
        settled = true;
        reject(new Error(stderr.trim() || "The local API did not start."));
      }
    }, 10000);
    const finish = (error, value) => {
      if (settled) {
        return;
      }
      settled = true;
      clearTimeout(timer);
      if (error) {
        reject(error);
        return;
      }
      resolve(value);
    };
    let announced = false;
    child.stdout.on("data", (chunk) => {
      const text = chunk.toString();
      if (announced) {
        process.stdout.write(text);
        return;
      }
      buffer += text;
      const newline = buffer.indexOf("\n");
      if (newline === -1) {
        return;
      }
      const line = buffer.slice(0, newline);
      const rest = buffer.slice(newline + 1);
      buffer = "";
      try {
        const info = JSON.parse(line);
        if (!info.ok || !info.url) {
          finish(new Error(info.error || "The local API did not start."));
          return;
        }
        apiBase = info.url;
        apiToken = token;
        announced = true;
        if (rest) {
          process.stdout.write(rest);
        }
        finish(null, info);
      } catch (error) {
        finish(error);
      }
    });
    child.stderr.on("data", (chunk) => {
      const text = chunk.toString();
      process.stderr.write(text);
      stderr += text;
      if (stderr.length > 16000) {
        stderr = stderr.slice(-8000);
      }
    });
    child.on("error", (error) => finish(error));
    child.on("close", (code) => {
      apiStopped = `Python exited with code ${code}. ${stderr.trim().slice(-500)}`.trim();
      finish(new Error(stderr.trim() || `Python exited with code ${code}`));
    });
  });
}

function stopApi() {
  if (apiProcess && !apiProcess.killed) {
    apiProcess.kill();
  }
}

function openNotice(notice) {
  if (!mainWindow) {
    return;
  }
  if (mainWindow.isMinimized()) {
    mainWindow.restore();
  }
  mainWindow.show();
  mainWindow.focus();
  mainWindow.webContents.send("notification:open", notice);
}

function showPlatformBanner(title, body) {
  if (process.platform === "darwin") {
    execFile("/usr/bin/osascript", [
      "-e",
      `display notification ${JSON.stringify(body)} with title ${JSON.stringify(title)}`,
    ]);
    return;
  }
  if (process.platform === "linux") {
    execFile("notify-send", ["--app-name=System Helper", title, body], () => {});
  }
}

function showNotification(notice) {
  const title = notice.title || "System Helper";
  const body = notice.body || "";
  showPlatformBanner(title, body);
  if (!Notification.isSupported()) {
    return { shown: true };
  }
  const note = new Notification({ title, body });
  note.on("click", () => openNotice(notice));
  note.show();
  return { shown: true };
}

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1040,
    height: 760,
    minWidth: 720,
    minHeight: 560,
    title: "System Helper",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  mainWindow.loadFile(path.join(__dirname, "renderer", "index.html"));
}

app.setName("System Helper");
if (process.platform === "win32") {
  app.setAppUserModelId("com.systemhelper.app");
}

app.whenReady().then(async () => {
  let apiInfo = { ok: false, error: "The local API did not start." };
  try {
    apiInfo = await startApi();
  } catch (error) {
    apiInfo = { ok: false, error: error.message };
  }
  ipcMain.handle("environment:status", () => apiInfo);
  ipcMain.handle("notify", (_event, notice) => showNotification(notice));
  ipcMain.handle("api:request", async (_event, request) => {
    if (!apiBase) {
      throw new Error(apiInfo.error || "The local API is not running.");
    }
    let response;
    try {
      response = await fetch(`${apiBase}${request.path}`, {
        method: request.method,
        headers: { "x-system-helper-token": apiToken, ...(request.body === undefined ? {} : { "content-type": "application/json" }) },
        body: request.body === undefined ? undefined : JSON.stringify(request.body),
      });
    } catch (error) {
      // A crashed Python process drops the connection just before it reports its exit.
      await new Promise((resolve) => setTimeout(resolve, 300));
      const cause = (error.cause && (error.cause.code || error.cause.message)) || error.message;
      throw new Error(apiStopped ? `The local API stopped. ${apiStopped}` : `The local API did not answer (${cause}).`);
    }
    const text = await response.text();
    const data = text ? JSON.parse(text) : null;
    if (!response.ok) {
      throw new Error((data && data.error) || `Request failed (${response.status})`);
    }
    return data;
  });
  createWindow();

  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0) {
      createWindow();
    }
  });
});

app.on("before-quit", stopApi);

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") {
    app.quit();
  }
});

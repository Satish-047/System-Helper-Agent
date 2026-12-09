const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("systemHelper", {
  environmentStatus: () => ipcRenderer.invoke("environment:status"),
  api: (method, path, body) => ipcRenderer.invoke("api:request", { method, path, body }),
  notify: (notice) => ipcRenderer.invoke("notify", notice),
  onNotificationOpen: (callback) => {
    ipcRenderer.on("notification:open", (_event, notice) => callback(notice));
  },
});

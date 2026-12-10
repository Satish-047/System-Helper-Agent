/* The one shell transcript. macOS, Windows, and Linux use this same prompt. */
function activityLines(snapshot) {
  const terminal = (snapshot && snapshot.terminal) || [];
  const shown = terminal.map((text) => (String(text).startsWith("$ ") ? `> ${text.slice(2)}` : String(text)));
  if (!shown.length || shown[0] !== "> ") {
    shown.unshift("> ");
  }
  return shown;
}

function pinnedToBottom(scrollTop, scrollHeight, clientHeight) {
  if (!clientHeight) {
    return true;
  }
  return scrollHeight - scrollTop - clientHeight < 24;
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = { activityLines, pinnedToBottom };
}

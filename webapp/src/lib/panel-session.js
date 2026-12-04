// Web storage holds only whether the previous session ended locally.
const SIGNED_OUT_KEY = "aether.panel.signed-out";
export const inShell = typeof window !== "undefined" && Boolean(window.__AETHER_SHELL__);
const bridge = inShell ? window.aetherSession : null;
let nativeRead;

export const persistence = inShell ? (bridge ? "app" : "") : "browser";
export const sessionCredentials = inShell ? "omit" : "same-origin";

export function browserMayResume() {
  try {
    return !localStorage.getItem(SIGNED_OUT_KEY);
  } catch {
    return true;
  }
}

export function rememberSession(token, persistent) {
  if (inShell) {
    if (persistent) bridge?.postMessage(JSON.stringify({ method: "remember", token }));
    return;
  }
  try {
    localStorage.removeItem(SIGNED_OUT_KEY);
  } catch { /* storage unavailable */ }
}

export function forgetSession(ended = false) {
  if (inShell) {
    bridge?.postMessage(JSON.stringify({ method: "forget" }));
  } else if (ended) {
    try {
      localStorage.setItem(SIGNED_OUT_KEY, "1");
    } catch { /* the server still clears its cookie */ }
  }
}

export function readNativeSession() {
  if (!bridge) return Promise.resolve("");
  if (!nativeRead) {
    nativeRead = new Promise((resolve, reject) => {
      const finish = () => {
        clearTimeout(timer);
        bridge.onmessage = null;
      };
      const timer = setTimeout(() => {
        finish();
        reject(new Error("The app could not check its saved sign-in."));
      }, 2_000);
      bridge.onmessage = ({ data }) => {
        finish();
        resolve(typeof data === "string" ? data : "");
      };
      bridge.postMessage(JSON.stringify({ method: "restore" }));
    }).finally(() => { nativeRead = null; });
  }
  return nativeRead;
}

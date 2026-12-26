import { apiFetch, apiWebSocketUrl, getAccessToken } from "./api";

let socket: WebSocket | null = null;
let heartbeat: number | null = null;
let reconnectTimer: number | null = null;
let listeners = 0;
let generation = 0;
let connecting = false;
let reconnectAttempts = 0;
let lastEventId = 0;

function status(value: string) {
  window.dispatchEvent(new CustomEvent("sound-buddy-realtime-status", { detail: value }));
}

function dispatchRealtime(type: string, data: unknown = null) {
  window.dispatchEvent(new CustomEvent("sound-buddy-realtime", { detail: { type, data } }));
}

export function startRealtime() {
  listeners += 1;
  if (!socket && !connecting) void connect();
  let stopped = false;
  return () => {
    if (stopped) return;
    stopped = true;
    listeners = Math.max(0, listeners - 1);
    if (!listeners) disconnect();
  };
}

async function connect() {
  const token = getAccessToken();
  if (!token || listeners === 0 || socket || connecting) return;
  connecting = true;
  const version = generation;
  status("connecting");
  let connection: WebSocket;
  try {
    const { ticket } = await apiFetch<{ ticket: string }>("/api/auth/realtime-ticket", { method: "POST" });
    if (version !== generation || !listeners || token !== getAccessToken()) return;
    lastEventId = 0;
    connection = new WebSocket(`${apiWebSocketUrl()}?ticket=${encodeURIComponent(ticket)}`);
    socket = connection;
  } catch {
    if (version === generation) {
      status("disconnected");
      scheduleReconnect();
    }
    return;
  } finally {
    if (version === generation) connecting = false;
  }
  connection.onopen = () => {
    if (socket !== connection || version !== generation) return;
    reconnectAttempts = 0;
    status("connected");
    // Re-read server state after a disconnect; event sequences are not durable
    // across Render instances and may restart from zero.
    dispatchRealtime("resync");
    heartbeat = window.setInterval(() => {
      if (connection.readyState === WebSocket.OPEN) connection.send("ping");
    }, 25000);
  };
  connection.onmessage = event => {
    if (socket !== connection || version !== generation) return;
    try {
      const message = JSON.parse(event.data) as { id?: number; type?: string; data?: unknown };
      if (message.type === "connected") return;
      if (typeof message.id === "number") {
        if (message.id <= lastEventId) return;
        lastEventId = message.id;
      }
      window.dispatchEvent(new CustomEvent("sound-buddy-realtime", { detail: message }));
    } catch { /* ignore malformed frames */ }
  };
  connection.onclose = () => {
    if (socket !== connection || version !== generation) return;
    if (heartbeat !== null) window.clearInterval(heartbeat);
    heartbeat = null;
    socket = null;
    status("disconnected");
    scheduleReconnect();
  };
  connection.onerror = () => connection.close();
}

function scheduleReconnect() {
  if (listeners > 0 && getAccessToken() && reconnectTimer === null) {
    const delay = Math.min(30000, 1000 * 2 ** reconnectAttempts++);
    status("reconnecting");
    reconnectTimer = window.setTimeout(() => { reconnectTimer = null; void connect(); }, delay);
  }
}

function reconnectWhenVisible() {
  if (document.visibilityState !== "visible" || !listeners) return;
  if (!socket && reconnectTimer === null) void connect();
  else if (socket?.readyState === WebSocket.OPEN) dispatchRealtime("resync");
}

function disconnect() {
  generation += 1;
  connecting = false;
  if (reconnectTimer !== null) window.clearTimeout(reconnectTimer);
  reconnectTimer = null;
  if (heartbeat !== null) window.clearInterval(heartbeat);
  heartbeat = null;
  const prior = socket;
  socket = null;
  prior?.close();
  reconnectAttempts = 0;
  status("disconnected");
}

export function stopAllRealtime() {
  listeners = 0;
  disconnect();
}

if (typeof document !== "undefined") {
  document.addEventListener("visibilitychange", reconnectWhenVisible);
  window.addEventListener("sound-buddy-auth-change", () => {
    if (!getAccessToken()) stopAllRealtime();
  });
}

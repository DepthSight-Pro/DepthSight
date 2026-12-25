type SocketHooks = {
	onOpen: (ws: WebSocket) => void;
	onMessage: (ws: WebSocket, message: unknown) => void;
	ping?: string;
};

/** Browser connections exist only while a funding subscriber needs them. */
export function openFundingSocket(url: string, hooks: SocketHooks) {
	let ws: WebSocket | null = null;
	let closed = false;
	let retry: ReturnType<typeof setTimeout> | undefined;
	let heartbeat: ReturnType<typeof setInterval> | undefined;
	let delay = 3_000;
	let lastFrame = 0;

	const schedule = () => {
		if (closed || retry !== undefined) return;
		retry = setTimeout(() => {
			retry = undefined;
			connect();
		}, delay);
		delay = Math.min(delay * 2, 30_000);
	};

	const connect = () => {
		if (closed) return;
		let socket: WebSocket;
		try {
			socket = new WebSocket(url);
		} catch {
			schedule();
			return;
		}
		ws = socket;
		const connectedAt = Date.now();
		lastFrame = connectedAt;
		heartbeat = setInterval(() => {
			if (ws !== socket) return;
			if (
				(socket.readyState === WebSocket.CONNECTING && Date.now() - lastFrame > 20_000) ||
				Date.now() - lastFrame > 90_000
			) {
				socket.close();
			} else if (hooks.ping && socket.readyState === WebSocket.OPEN) {
				socket.send(hooks.ping);
			}
		}, 25_000);
		socket.onopen = () => {
			if (ws !== socket || closed) return;
			try { hooks.onOpen(socket); } catch { socket.close(); }
		};
		socket.onmessage = (event) => {
			if (ws !== socket || closed) return;
			lastFrame = Date.now();
			// Some exchanges answer the application heartbeat with a plain pong.
			if (event.data === "pong") return;
			try {
				hooks.onMessage(socket, JSON.parse(event.data as string));
				if (lastFrame - connectedAt >= 30_000) delay = 3_000;
			} catch {
				/* Ignore malformed frames. */
			}
		};
		socket.onerror = () => socket.close();
		socket.onclose = () => {
			if (ws !== socket) return;
			ws = null;
			clearInterval(heartbeat);
			schedule();
		};
	};

	connect();
	return {
		close() {
			if (closed) return;
			closed = true;
			clearTimeout(retry);
			clearInterval(heartbeat);
			const socket = ws;
			ws = null;
			socket?.close();
		},
	};
}

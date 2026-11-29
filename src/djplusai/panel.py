"""A small always-on-top DJ panel that docks beside Mixxx: chat, live suggestions and deck status.

Stock Mixxx cannot host custom widgets (controller mappings have no UI and skins have no text
input), so the panel is its own window. It uses Tkinter from the standard library, runs the DJ
runtime on a background asyncio thread and talks to Claude through the same ClaudeDJ agent as
`djplusai chat`.
"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

# How long a suggestion stays up: countdown ideas until their moment has passed,
# on-demand ideas (no countdown) for a while so there is time to pick one.
EXPIRE_GRACE_S = 2.0
UNTIMED_TTL_S = 90.0
MAX_CARDS = 5


def fmt_time(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "-:--"
    s = int(seconds)
    return f"{s // 60}:{s % 60:02d}"


def deck_line(deck: dict[str, Any]) -> str | None:
    """One-line summary of a deck from get_status, or None when nothing is loaded."""
    track = deck.get("track")
    if not track or not deck.get("loaded"):
        return None
    name = f"{track['artist']} - {track['title']}" if track.get("artist") else track.get("title", "?")
    if len(name) > 42:
        name = name[:41] + "…"
    state = "▶" if deck.get("playing") else "❚❚"
    bpm = deck.get("bpm") or track.get("bpm") or 0
    extra = " · loop" if (deck.get("loop") or {}).get("enabled") else ""
    return (
        f"D{deck['deck']} {state} {name}\n"
        f"   {fmt_time(deck.get('position_s'))} / -{fmt_time(deck.get('remaining_s'))} · {bpm:.0f} BPM{extra}"
    )


@dataclass
class Card:
    id: str
    name: str
    why: str
    incoming: str
    deadline: float | None  # monotonic time of the moment, None when the idea is not timed
    expires: float

    def countdown(self, now: float) -> str:
        if self.deadline is None:
            return ""
        left = self.deadline - now
        return "now" if left <= 0.5 else f"in {left:.0f}s"


@dataclass
class IdeaBoard:
    """The suggestions on screen: newest first, deduplicated by id, dropped once their moment passes."""

    cards: dict[str, Card] = field(default_factory=dict)

    def add(self, idea: dict[str, Any], now: float) -> None:
        in_s = idea.get("in_s")
        deadline = None if in_s is None else now + float(in_s)
        expires = deadline + EXPIRE_GRACE_S if deadline is not None else now + UNTIMED_TTL_S
        inc = idea.get("incoming") or {}
        incoming = f"{inc['artist']} - {inc['title']}" if inc.get("artist") else inc.get("title", "?")
        self.cards.pop(idea["id"], None)
        self.cards[idea["id"]] = Card(idea["id"], idea.get("name", "Idea"), idea.get("why", ""), incoming, deadline, expires)

    def remove(self, idea_id: str) -> None:
        self.cards.pop(idea_id, None)

    def live(self, now: float) -> list[Card]:
        for cid in [c.id for c in self.cards.values() if c.expires <= now]:
            del self.cards[cid]
        return list(reversed(self.cards.values()))[:MAX_CARDS]


class Bridge:
    """Runs the DJ runtime and the Claude agent on a private asyncio loop; results land in `events`."""

    def __init__(self, runtime_kwargs: dict[str, Any], model: str | None, effort: str | None) -> None:
        self.runtime_kwargs = runtime_kwargs
        self.model = model
        self.effort = effort
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.loop = asyncio.new_event_loop()
        self.rt: Any = None
        self.agent: Any = None
        self._chat_lock: asyncio.Lock | None = None
        self._poller: asyncio.Task[None] | None = None
        self._thread = threading.Thread(target=self.loop.run_forever, name="djplusai-panel", daemon=True)

    def start(self) -> None:
        self._thread.start()
        self.submit(self._start())

    def submit(self, coro: Any) -> None:
        asyncio.run_coroutine_threadsafe(coro, self.loop)

    def emit(self, kind: str, payload: Any) -> None:
        self.events.put((kind, payload))

    async def _start(self) -> None:
        from .agent import ClaudeDJ
        from .runtime import build_runtime

        self._chat_lock = asyncio.Lock()
        try:
            self.rt = build_runtime(**self.runtime_kwargs)
            await self.rt.start()
        except Exception as exc:
            self.emit("error", f"Could not start the DJ engine: {exc}")
            return
        if self.rt.tools.watcher:
            self.rt.tools.watcher.listeners.append(lambda idea: self.emit("idea", idea.as_dict()))
        try:
            self.agent = ClaudeDJ(self.rt.tools, model=self.model, effort=self.effort)
            self.emit("info", f"Connected ({self.rt.backend.name}, {self.agent.model}). Tell me what you want to hear.")
        except Exception as exc:
            self.emit(
                "error",
                f"Chat is off: {exc}. Set ANTHROPIC_API_KEY (or run `ant auth login`) and reopen the panel. "
                "Suggestions and the buttons still work.",
            )
        self._poller = self.loop.create_task(self._poll_status())

    async def _poll_status(self) -> None:
        while True:
            try:
                self.emit("status", await self.rt.tools.call("get_status", {}))
            except Exception:  # Mixxx restarting or busy; try again next tick
                pass
            await asyncio.sleep(1.0)

    def chat(self, text: str) -> None:
        async def run() -> None:
            if self.agent is None:
                self.emit("error", "Chat is off (no Anthropic API key).")
                return
            assert self._chat_lock is not None
            async with self._chat_lock:
                self.emit("busy", True)
                try:
                    reply = await self.agent.send(text, on_tool=lambda *ev: self.emit("tool", ev))
                    self.emit("reply", reply)
                except Exception as exc:  # keep the set going if one request fails
                    self.emit("error", f"Request failed: {type(exc).__name__}: {exc}")
                finally:
                    self.emit("busy", False)

        self.submit(run())

    def call(self, tool: str, args: dict[str, Any], on_done: Callable[[dict[str, Any]], None] | None = None) -> None:
        async def run() -> None:
            if self.rt is None:
                return
            res = await self.rt.tools.call(tool, args)
            if on_done:
                self.emit("callback", (on_done, res))

        self.submit(run())

    def autopilot(self, on: bool, on_done: Callable[[dict[str, Any]], None]) -> None:
        async def run() -> None:
            if self.rt is None:
                return
            res = await self.rt.tools.call("autopilot", {"on": on})
            ap = self.rt.tools.autopilot
            if ap is not None and not getattr(ap, "_panel_hooked", False):
                ap.listeners.append(lambda text: self.emit("info", f"autopilot  {text}"))
                ap._panel_hooked = True
            self.emit("callback", (on_done, res))

        self.submit(run())

    def close(self) -> None:
        async def stop() -> None:
            if self._poller is not None:
                self._poller.cancel()
            if self.rt is not None:
                await self.rt.close()

        fut = asyncio.run_coroutine_threadsafe(stop(), self.loop)
        try:
            fut.result(timeout=5)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)


# ---------------------------------------------------------------------- UI
BG, PANEL, CARD, FG, DIM, ACCENT, ERR = "#15161a", "#1d1f25", "#262932", "#e8e8ec", "#8a8d98", "#4fd1c5", "#ff6b6b"
FONT = ("Segoe UI", 10)
BOLD = ("Segoe UI", 10, "bold")
SMALL = ("Segoe UI", 9)
MONO = ("Consolas", 9)


class PanelApp:
    def __init__(self, bridge: Bridge, dock: str = "right", width: int = 400, topmost: bool = True) -> None:
        import tkinter as tk

        self.tk = tk
        self.bridge = bridge
        self.board = IdeaBoard()
        self.root = tk.Tk()
        self.root.title("DJ+AI")
        self.root.configure(bg=BG)
        self.root.attributes("-topmost", topmost)
        self.root.minsize(300, 420)
        self._place(dock, width)
        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self._close)

    def _place(self, dock: str, width: int) -> None:
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        h = max(420, sh - 80)
        if dock == "right":
            self.root.geometry(f"{width}x{h}+{sw - width}+0")
        elif dock == "left":
            self.root.geometry(f"{width}x{h}+0+0")
        else:
            self.root.geometry(f"{width}x{min(h, 760)}")

    def _build(self) -> None:
        tk = self.tk
        pad = {"padx": 10}

        tk.Label(self.root, text="DECKS", bg=BG, fg=DIM, font=SMALL, anchor="w").pack(fill="x", pady=(8, 2), **pad)
        self.decks = tk.Label(self.root, text="Connecting to Mixxx…", bg=PANEL, fg=FG, font=MONO, anchor="w", justify="left", padx=8, pady=6)
        self.decks.pack(fill="x", **pad)

        head = tk.Frame(self.root, bg=BG)
        head.pack(fill="x", pady=(10, 2), **pad)
        tk.Label(head, text="SUGGESTIONS", bg=BG, fg=DIM, font=SMALL).pack(side="left")
        self._button(head, "Stop all", self._stop_jobs).pack(side="right")
        self._button(head, "Suggest", self._suggest).pack(side="right", padx=(0, 6))
        self.auto_btn = self._button(head, "Autopilot: off", self._toggle_autopilot)
        self.auto_btn.pack(side="right", padx=(0, 6))
        self._auto_on = False
        self.cards = tk.Frame(self.root, bg=BG)
        self.cards.pack(fill="x", **pad)
        self._card_sig: tuple = ()
        self._countdowns: list[tuple[Any, Card]] = []

        tk.Label(self.root, text="CHAT", bg=BG, fg=DIM, font=SMALL, anchor="w").pack(fill="x", pady=(10, 2), **pad)
        box = tk.Frame(self.root, bg=BG)
        box.pack(fill="x", side="bottom", pady=(4, 10), **pad)
        self.entry = tk.Entry(box, bg=PANEL, fg=FG, insertbackground=FG, relief="flat", font=FONT)
        self.entry.pack(side="left", fill="x", expand=True, ipady=6)
        self.entry.bind("<Return>", lambda _e: self._send())
        self.send_btn = self._button(box, "Send", self._send)
        self.send_btn.pack(side="right", padx=(6, 0))
        self.entry.focus_set()

        frame = tk.Frame(self.root, bg=BG)
        frame.pack(fill="both", expand=True, **pad)
        scroll = tk.Scrollbar(frame)
        scroll.pack(side="right", fill="y")
        self.log = tk.Text(
            frame, bg=PANEL, fg=FG, relief="flat", wrap="word", font=FONT, padx=8, pady=6,
            yscrollcommand=scroll.set, state="disabled", cursor="arrow",
        )
        self.log.pack(side="left", fill="both", expand=True)
        scroll.config(command=self.log.yview)
        self.log.tag_config("you", foreground=FG, font=BOLD)
        self.log.tag_config("dj", foreground=ACCENT)
        self.log.tag_config("tool", foreground=DIM, font=MONO)
        self.log.tag_config("err", foreground=ERR)
        self.log.tag_config("info", foreground=DIM)

    def _button(self, parent: Any, text: str, cmd: Callable[[], None]) -> Any:
        return self.tk.Button(
            parent, text=text, command=cmd, bg=CARD, fg=FG, activebackground=ACCENT, activeforeground=BG,
            relief="flat", font=SMALL, padx=8, pady=2, cursor="hand2",
        )

    # ---------------------------------------------------------- actions
    def _write(self, text: str, tag: str) -> None:
        self.log.config(state="normal")
        self.log.insert("end", text + "\n", tag)
        self.log.config(state="disabled")
        self.log.see("end")

    def _send(self) -> None:
        text = self.entry.get().strip()
        if not text:
            return
        self.entry.delete(0, "end")
        self._write(f"you  {text}", "you")
        self.bridge.chat(text)

    def _run_idea(self, card: Card) -> None:
        self.board.remove(card.id)
        self._write(f"▶ {card.name} into {card.incoming}", "info")
        self.bridge.call("run_idea", {"idea_id": card.id}, self._after_action)

    def _suggest(self) -> None:
        status = self._last_status or {}
        playing = [d["deck"] for d in status.get("decks", []) if d.get("playing")]
        if not playing:
            self._write("Start a track first; suggestions are for what comes next.", "info")
            return
        self.bridge.call("recommend_transitions", {"from_deck": playing[0], "limit": 4}, self._show_suggestions)

    def _show_suggestions(self, res: dict[str, Any]) -> None:
        if "error" in res:
            self._write(f"Suggest failed: {res['error']}", "err")
            return
        ideas = res.get("ideas", [])
        if not ideas:
            self._write("No ideas yet. Add a few more songs to the library.", "info")
        now = time.monotonic()
        for idea in reversed(ideas):
            self.board.add(idea, now)

    def _toggle_autopilot(self) -> None:
        self.bridge.autopilot(not self._auto_on, self._show_autopilot)

    def _show_autopilot(self, res: dict[str, Any]) -> None:
        if "error" in res:
            self._write(f"!! {res['error']}", "err")
            return
        self._auto_on = bool(res.get("on"))
        self.auto_btn.config(text=f"Autopilot: {'on' if self._auto_on else 'off'}",
                             bg=ACCENT if self._auto_on else CARD, fg=BG if self._auto_on else FG)
        self._write("Autopilot on: I'll pick and mix the next track near the end of each song."
                    if self._auto_on else "Autopilot off.", "info")

    def _stop_jobs(self) -> None:
        self.bridge.call("cancel_job", {}, self._after_action)

    def _after_action(self, res: dict[str, Any]) -> None:
        if "error" in res:
            self._write(f"!! {res['error']}", "err")
        elif "cancelled" in res:
            self._write(f"Stopped {len(res['cancelled'])} running job(s).", "info")

    # ---------------------------------------------------------- refresh
    _last_status: dict[str, Any] | None = None

    def _render_status(self, st: dict[str, Any]) -> None:
        self._last_status = st
        lines = [ln for ln in (deck_line(d) for d in st.get("decks", [])) if ln]
        jobs = st.get("jobs") or []
        if jobs:
            lines.append("⏱ " + "; ".join(j.get("description", "job") for j in jobs[:2]))
        if not st.get("connected", True):
            lines.insert(0, "Mixxx is not answering (is it open with the DJPlusAI mapping enabled?)")
        self.decks.config(text="\n".join(lines) or "No tracks loaded")

    def _render_cards(self) -> None:
        tk = self.tk
        now = time.monotonic()
        live = self.board.live(now)
        sig = tuple(c.id for c in live)
        if sig != self._card_sig:
            self._card_sig = sig
            for child in self.cards.winfo_children():
                child.destroy()
            self._countdowns = []
            if not live:
                tk.Label(self.cards, text="Live ideas show up here as the music plays. Or press Suggest.",
                         bg=BG, fg=DIM, font=SMALL, anchor="w", justify="left", wraplength=360).pack(fill="x")
            for card in live:
                f = tk.Frame(self.cards, bg=CARD, padx=8, pady=6)
                f.pack(fill="x", pady=3)
                top = tk.Frame(f, bg=CARD)
                top.pack(fill="x")
                tk.Label(top, text=f"{card.name} → {card.incoming}", bg=CARD, fg=FG, font=BOLD, anchor="w",
                         justify="left", wraplength=250).pack(side="left", fill="x", expand=True)
                self._button(top, "Do it", lambda c=card: self._run_idea(c)).pack(side="right")
                cd = tk.Label(top, text="", bg=CARD, fg=ACCENT, font=SMALL)
                cd.pack(side="right", padx=6)
                self._countdowns.append((cd, card))
                tk.Label(f, text=card.why, bg=CARD, fg=DIM, font=SMALL, anchor="w", justify="left",
                         wraplength=340).pack(fill="x", pady=(2, 0))
        for label, card in self._countdowns:
            label.config(text=card.countdown(now))

    def _pump(self) -> None:
        try:
            while True:
                kind, payload = self.bridge.events.get_nowait()
                if kind == "status":
                    self._render_status(payload)
                elif kind == "idea":
                    self.board.add(payload, time.monotonic())
                elif kind == "reply":
                    self._write(f"dj   {payload}", "dj")
                elif kind == "tool":
                    from .agent import format_tool_event

                    self._write(format_tool_event(*payload).strip(), "tool")
                elif kind == "busy":
                    self.send_btn.config(text="…" if payload else "Send")
                elif kind == "callback":
                    fn, res = payload
                    fn(res)
                elif kind == "error":
                    self._write(payload, "err")
                else:
                    self._write(str(payload), "info")
        except queue.Empty:
            pass
        self._render_cards()
        self.root.after(100, self._pump)

    def _close(self) -> None:
        self.bridge.close()
        self.root.destroy()

    def run(self) -> None:
        self.bridge.start()
        self._render_cards()
        self.root.after(100, self._pump)
        self.root.mainloop()


def run_panel(runtime_kwargs: dict[str, Any], model: str | None = None, effort: str | None = None,
              dock: str = "right", width: int = 400, topmost: bool = True) -> int:
    PanelApp(Bridge(runtime_kwargs, model, effort), dock=dock, width=width, topmost=topmost).run()
    return 0

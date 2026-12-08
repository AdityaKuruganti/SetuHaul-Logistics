"""The Gradio driver chat. All state of a visitor lives in one server-side `gr.State` dict (the api session token is in
it and nowhere else: never in a component value, never in the page, never logged)."""
from __future__ import annotations

import html
import logging
import threading
import uuid
from pathlib import Path
from dataclasses import dataclass, field
from types import SimpleNamespace

import gradio as gr

from driver_app.client import SESSION_ENDED, ApiClient, ApiError

log = logging.getLogger("driver_app")
MAX_BUTTONS = 6  # action buttons (Report a delay, ...)
MAX_CHIPS = 3  # up to this many offered windows show as chips; more become a dropdown + Pick
MAX_OPTIONS = 30
CONFIRMED_STATES = frozenset({"CONFIRMED", "IN_PROGRESS"})
DEFAULT_POLL_S = 10
DEFAULT_MAX_CHARS = 2000
GENERIC_ERROR = "Something went wrong. Please try again in a moment."
# The temporary 'bot is typing' bubble: plain markup (span + i, class only) that passes sanitize_html / allow_tags=False;
# orbit.css animates the dots (static '...' under prefers-reduced-motion).
TYPING_HTML = '<span class="o-typing" aria-label="Assistant is typing"><i></i><i></i><i></i></span>'
CSS_PATH = Path(__file__).with_name("orbit.css")
# gr.Dropdown has no placeholder option: the small script below sets it on the offered-windows dropdown's input.
_PLACEHOLDER_JS = ("<script>(function(){function f(){var i=document.querySelector('#opt-dropdown input');"
                   "if(i&&!i.placeholder){i.placeholder='Choose a window';}}"
                   "new MutationObserver(f).observe(document.documentElement,{childList:true,subtree:true});f();})();</script>")
# One random id per server process. A page loaded before a rebuild polls /build and reloads itself when the id changes
# (Gradio routes events by position, so a stale page would hit the wrong handlers on the new server).
BUILD_ID = uuid.uuid4().hex[:12]
_RELOAD_JS = ("<script>(function(){var id='" + BUILD_ID + "';var base=location.pathname.replace(/\\/+$/,'');"
              "function c(){fetch(base+'/build',{cache:'no-store'}).then(function(r){return r.ok?r.text():null;})"
              ".then(function(t){if(t&&t.trim()&&t.trim()!==id){location.reload();}}).catch(function(){});}"
              "setInterval(c,15000);})();</script>")
HEAD = (f"<style>{Path(__file__).with_name('orbit-light.css').read_text(encoding='utf-8')}</style>"
        f"{_PLACEHOLDER_JS}{_RELOAD_JS}")

# Gradio 6 applies theme / css at mount (or launch) time, not in gr.Blocks(): __main__ passes THEME and CSS_PATH to
# gr.mount_gradio_app(theme=..., css_paths=..., head=...). No remote fonts: system stacks only.
_SANS = ["Inter", "Segoe UI Variable Text", "Segoe UI", "system-ui", "-apple-system", "Roboto", "sans-serif"]
_MONO = ["ui-monospace", "SF Mono", "Cascadia Mono", "Cascadia Code", "JetBrains Mono", "Consolas", "Roboto Mono",
         "Liberation Mono", "Menlo", "monospace"]
_GRAD = "linear-gradient(135deg,#22D3EE 0%,#6366F1 55%,#A78BFA 100%)"
THEME = gr.themes.Base(
    primary_hue="cyan", secondary_hue="indigo", neutral_hue="slate", radius_size="lg",
    font=_SANS, font_mono=_MONO,
).set(
    body_background_fill="transparent", body_background_fill_dark="transparent",
    button_primary_background_fill=_GRAD, button_primary_background_fill_hover=_GRAD,
    button_primary_background_fill_dark=_GRAD, button_primary_background_fill_hover_dark=_GRAD,
    button_primary_text_color="white", button_primary_text_color_dark="white",
    button_primary_border_color="transparent", button_primary_border_color_dark="transparent",
)


def esc(value) -> str:
    """Everything that comes from the api (bot, ops, order data) is shown as text, never as markup."""
    return html.escape(str(value if value is not None else ""), quote=True)


def client_ip(request) -> str | None:
    """Real client IP: the proxy's own X-Forwarded-For entry (rightmost), else the socket peer."""
    if request is None:
        return None
    xff = (getattr(request, "headers", None) or {}).get("x-forwarded-for", "")
    parts = [p.strip() for p in xff.split(",") if p.strip()]
    if parts:
        return parts[-1]
    return getattr(getattr(request, "client", None), "host", None)


def card_markdown(card: dict | None) -> str:
    """'Confirmed' appears only when the api says CONFIRMED / IN_PROGRESS."""
    if not card or card.get("state") in (None, "", "NONE"):
        return "**No booking yet.**"
    state = card["state"]
    head = ("**Confirmed by ops.**" if state in CONFIRMED_STATES
            else "**Held / requested, not confirmed.** Waiting for ops to confirm.")
    rows = [("Order", card.get("order_reference")), ("Destination", card.get("destination"))]
    if state not in ("HELD", "REQUESTED"):  # window, dock and arrive-by only once ops has confirmed
        rows += [("Window", card.get("window")), ("Dock", card.get("dock")), ("Arrive by", card.get("arrive_by"))]
    if state == "HELD":
        rows.append(("Hold expires", card.get("expires")))
    lines = [head, *[f"- {k}: **{esc(v)}**" for k, v in rows if v]]
    if state in ("HELD", "REQUESTED"):
        lines.append("Not sent to ops yet." if state == "HELD" else "Request sent to ops.")
        lines[-1] += " Your time shows here once ops confirms."
    return "\n".join(lines)


@dataclass
class View:
    signed_in: bool = False
    error: str = ""
    notice: str = ""
    messages: list[dict] = field(default_factory=list)
    card: str = ""
    buttons: list[tuple[str, str]] = field(default_factory=list)  # actions: (label, text)
    options: list[tuple[str, str]] = field(default_factory=list)  # offered windows: (label, text), numbered by the bot
    clear_box: bool = False
    ignored: bool = False  # a send for this visitor is already in flight: nothing to render


class Controller:
    """UI logic, free of Gradio types. `state` is the per-visitor dict; methods return (state, View)."""

    def __init__(self, client: ApiClient):
        self.client = client
        self._config: dict | None = None
        self._lock = threading.Lock()
        self._inflight: set[str] = set()  # session tokens with a send running (double-send guard)

    @property
    def config(self) -> dict:
        if self._config is None:
            try:
                self._config = self.client.config()
            except ApiError:
                return {}  # try again next time
        return self._config

    @property
    def poll_seconds(self) -> int:
        return int(self.config.get("driver_poll_seconds") or DEFAULT_POLL_S)

    def _chat_view(self, state: dict, ip: str | None, notice: str = "") -> tuple[dict, View]:
        data = self.client.chat(state["token"], ip=ip)
        msgs = [{"role": "user" if m.get("mine") else "assistant",
                 "content": esc(m.get("text")) if m.get("mine")
                 else f"**{esc(m.get('who') or m.get('sender'))}:**\n\n{esc(m.get('text'))}"}
                for m in data.get("messages", [])]
        buttons = [(a["label"], a["text"]) for a in data.get("actions", [])]
        options = [(a["label"], a["text"]) for a in data.get("option_buttons", [])][:MAX_OPTIONS]
        if data.get("takeover"):
            notice = notice or "An ops team member is replying in this chat."
        return state, View(True, notice=notice, messages=msgs, card=card_markdown(data.get("card")),
                           buttons=buttons[:MAX_BUTTONS], options=options)

    @staticmethod
    def _signed_out(error: str = "") -> tuple[dict, View]:
        return {}, View(False, error=error)

    def _guard(self, state: dict, ip, fn):
        if not state or not state.get("token"):
            return self._signed_out()
        try:
            return fn()
        except ApiError as exc:
            if exc.session_ended:
                return self._signed_out(SESSION_ENDED)
            try:
                return self._chat_view(state, ip, notice=exc.message)
            except ApiError:
                return state, View(True, notice=exc.message)

    def signin(self, code: str, truck: str, state: dict, ip: str | None) -> tuple[dict, View]:
        try:
            res = self.client.signin(code or "", truck or "", ip=ip)
        except ApiError as exc:
            log.info("sign-in failed")
            return self._signed_out(exc.message)
        state = {"token": res.token, "shipment_id": res.shipment_id}
        log.info("sign-in ok")
        return self._guard(state, ip, lambda: self._chat_view(state, ip))

    def refresh(self, state: dict, ip: str | None) -> tuple[dict, View]:
        return self._guard(state, ip, lambda: self._chat_view(state, ip))

    def send(self, text: str, state: dict, ip: str | None) -> tuple[dict, View]:
        text = (text or "").strip()
        if not text:
            return self.refresh(state, ip)
        cap = int(self.config.get("max_driver_message_chars") or DEFAULT_MAX_CHARS)

        def go():
            if len(text) > cap:
                return self._chat_view(state, ip, notice=f"That message is too long (maximum {cap} characters).")
            token = state["token"]
            with self._lock:
                if token in self._inflight:
                    return state, View(True, ignored=True)
                self._inflight.add(token)
            try:
                self.client.send(state["token"], text, ip=ip)
                _, view = self._chat_view(state, ip)
            finally:
                with self._lock:
                    self._inflight.discard(token)
            view.clear_box = True
            return state, view
        return self._guard(state, ip, go)

    def quick(self, index: int, state: dict, ip: str | None) -> tuple[dict, View]:
        """The text of a quick action is looked up again from the api's own list for this visitor."""
        def go():
            _, view = self._chat_view(state, ip)
            if index >= len(view.buttons):
                return state, view
            return self.send(view.buttons[index][1], state, ip)
        return self._guard(state, ip, go)

    def pick(self, text: str, state: dict, ip: str | None) -> tuple[dict, View]:
        """Send an offered window only if the api still lists exactly that text for this visitor."""
        def go():
            _, view = self._chat_view(state, ip)
            if text not in {t for _, t in view.options}:
                return state, view
            return self.send(text, state, ip)
        return self._guard(state, ip, go)

    def pick_index(self, index: int, state: dict, ip: str | None) -> tuple[dict, View]:
        def go():
            _, view = self._chat_view(state, ip)
            if index >= len(view.options):
                return state, view
            return self.send(view.options[index][1], state, ip)
        return self._guard(state, ip, go)

    def signout(self, state: dict, ip: str | None) -> tuple[dict, View]:
        if state and state.get("token"):
            self.client.signout(state["token"], ip=ip)
        return self._signed_out()


def build_app(client: ApiClient | None = None, *, api_base_url: str = "http://api:8000"):
    """-> (gr.Blocks demo, handlers). `handlers` are the plain callables wired to the UI (tests call them directly)."""
    ctl = Controller(client or ApiClient(api_base_url))

    n_outs = 7 + MAX_BUTTONS + MAX_CHIPS + 3

    def render(state: dict, view: View) -> list:
        if view.ignored:
            return [gr.skip()] * n_outs
        if view.signed_in:
            state["msgs"] = view.messages  # the optimistic bubbles are appended to this
        buttons = [gr.update(visible=False)] * MAX_BUTTONS
        for i, (label, _text) in enumerate(view.buttons):
            buttons[i] = gr.update(value=label, visible=True)
        chips = [gr.update(visible=False)] * MAX_CHIPS
        few = view.options if 0 < len(view.options) <= MAX_CHIPS else []
        for i, (label, _text) in enumerate(few):
            chips[i] = gr.update(value=label, visible=True)
        many = view.options if len(view.options) > MAX_CHIPS else []
        if many:
            sig = [t for _, t in many]
            if state.get("opts_sig") == sig:  # the 10 s poll must not wipe a choice the driver is making
                dropdown = gr.update(visible=True)
            else:
                state["opts_sig"] = sig
                dropdown = gr.update(choices=[(label, t) for label, t in many], value=None, visible=True)
            pick = gr.update(visible=True)
        else:
            if state.get("opts_sig"):
                state["opts_sig"] = None
            dropdown, pick = gr.update(choices=[], value=None, visible=False), gr.update(visible=False)
        return [state, gr.update(visible=not view.signed_in), gr.update(visible=view.signed_in), view.error,
                gr.update(value=view.messages), view.card, view.notice, *buttons, *chips, dropdown, pick,
                gr.update(value="") if view.clear_box else gr.update()]

    def h_signin(code, truck, state, request: gr.Request = None):
        return render(*ctl.signin(code, truck, state or {}, client_ip(request)))

    def h_refresh(state, request: gr.Request = None):
        if (state or {}).get("pending"):  # a send is running: do not wipe the optimistic bubbles
            return [gr.skip()] * n_outs
        return render(*ctl.refresh(state or {}, client_ip(request)))

    def h_send(text, state, request: gr.Request = None):
        return render(*ctl.send(text, state or {}, client_ip(request)))

    def h_quick(index):
        def run(state, request: gr.Request = None):
            return render(*ctl.quick(index, state or {}, client_ip(request)))
        return run

    def h_chip(index):
        def run(state, request: gr.Request = None):
            return render(*ctl.pick_index(index, state or {}, client_ip(request)))
        return run

    def h_pick(choice, state, request: gr.Request = None):
        return render(*ctl.pick(choice or "", state or {}, client_ip(request)))

    # ---- two-step send. Step 1 (begin_*, queue=False, no API call): show the driver's bubble + typing dots at once, clear
    # the box, disable Send, set state["pending"]. Step 2 (finish_*): the real handler; its render replaces the bubbles.
    def begin(display: str, state, pending_text: str | None = None):
        state = state if isinstance(state, dict) else {}
        display = (display or "").strip()
        if not display or not state.get("token") or state.get("pending"):
            return [gr.skip()] * (n_outs + 1)
        state["pending"] = True
        state["pending_text"] = pending_text
        msgs = [*state.get("msgs", []), {"role": "user", "content": esc(display)},
                {"role": "assistant", "content": TYPING_HTML}]
        out = [gr.skip()] * (n_outs + 1)
        out[0], out[4] = state, gr.update(value=msgs)
        out[-2] = gr.update(value="") if pending_text is not None else gr.skip()  # the message box
        out[-1] = gr.update(interactive=False)
        return out

    def begin_box(text, state):
        return begin(text, state, pending_text=(text or "").strip())

    def begin_label(label, state):  # quick action / chip: bubble shows the button label, the api's own text is sent
        return begin(label, state)

    def finish(state, request, call, restore: str | None = None):
        state = state if isinstance(state, dict) else {}
        try:
            out = call()
        except Exception:  # never leave the dots hanging; no message text in the log
            log.exception("send failed")
            out = render(state, View(True, notice=GENERIC_ERROR, messages=state.get("msgs", [])))
        if out[0] == gr.skip():  # another send of this visitor is running: just show the current chat
            out = render(*ctl.refresh(state, client_ip(request)))
        out[0].pop("pending", None)
        out[0].pop("pending_text", None)
        if restore and out[2].get("visible") and "value" not in out[-1]:
            out[-1] = gr.update(value=restore)  # not sent: give the text back so the driver can resend or shorten it
        return [*out, gr.update(interactive=True)]

    def no_send(state, request):
        """A finish_* that was not started by begin_* (stale page / misrouted event): never send, just refresh."""
        out = h_refresh(state, request)
        return [*out, gr.update(interactive=True)]

    def started(state) -> bool:
        return isinstance(state, dict) and bool(state.get("pending"))

    def finish_send(state, request: gr.Request = None):
        if not started(state):
            return no_send(state, request)
        text = (state or {}).get("pending_text") or ""
        return finish(state, request, lambda: h_send(text, state, request), restore=text)

    def finish_quick(index):
        def run(state, request: gr.Request = None):
            if not started(state):
                return no_send(state, request)
            return finish(state, request, lambda: h_quick(index)(state, request))
        return run

    def finish_chip(index):
        def run(state, request: gr.Request = None):
            if not started(state):
                return no_send(state, request)
            return finish(state, request, lambda: h_chip(index)(state, request))
        return run

    def finish_pick(choice, state, request: gr.Request = None):
        if not started(state):
            return no_send(state, request)
        return finish(state, request, lambda: h_pick(choice, state, request))

    def h_signout(state, request: gr.Request = None):
        return render(*ctl.signout(state or {}, client_ip(request)))

    with gr.Blocks(title="SetuHaul driver chat") as demo:
        state = gr.State({})
        gr.HTML('<div class="orbit-head"><span class="orbit-logo">S</span><span class="orbit-name">SetuHaul</span>'
                '<span class="orbit-tag">Driver</span><span class="orbit-online" title="Online"></span></div>',
                elem_id="orbit-header")
        with gr.Group(visible=True, elem_id="signin-card", elem_classes=["orbit-card"]) as signin_group:
            gr.Markdown("### Sign in\n\nUse the handover code and truck number from your dispatcher.",
                        elem_classes=["orbit-lead"])
            code = gr.Textbox(label="Handover code", max_lines=1, elem_id="code-box")
            truck = gr.Textbox(label="Truck number", max_lines=1, elem_id="truck-box")
            signin_btn = gr.Button("Sign in", variant="primary", elem_id="signin-btn")
            gr.HTML('<ol class="orbit-how"><li><b>1</b>Report a delay</li><li><b>2</b>Pick a window</li>'
                    '<li><b>3</b>Ops confirms</li></ol><div class="orbit-orbit"></div>', elem_id="orbit-how")
        error = gr.Markdown("", sanitize_html=True, elem_id="error-msg")
        with gr.Group(visible=False, elem_id="chat-card") as chat_group:
            card = gr.Markdown("", sanitize_html=True, elem_id="booking-card", elem_classes=["orbit-ticket"])
            notice = gr.Markdown("", sanitize_html=True, elem_id="notice-msg")
            chatbot = gr.Chatbot(height=420, sanitize_html=True, allow_tags=False, render_markdown=True, buttons=[],
                                 elem_id="orbit-chat", show_label=False)
            with gr.Row(elem_id="opt-chips"):
                chip_btns = [gr.Button("", visible=False, size="sm", elem_classes=["orbit-opt"]) for _ in range(MAX_CHIPS)]
            with gr.Row(elem_id="opt-pick"):
                opt_dd = gr.Dropdown(choices=[], value=None, visible=False, show_label=False, container=False,
                                     filterable=False, interactive=True, elem_id="opt-dropdown", scale=4,
                                     allow_custom_value=False)
                pick_btn = gr.Button("Pick", variant="primary", visible=False, size="sm", elem_id="opt-pick-btn", scale=1)
            with gr.Row(elem_id="quick-row"):
                quick_btns = [gr.Button("", visible=False, size="sm", elem_classes=["orbit-chip"])
                              for _ in range(MAX_BUTTONS)]
            with gr.Row(elem_id="composer"):
                box = gr.Textbox(show_label=False, placeholder="Type your message", scale=5, max_lines=4,
                                 elem_id="msg-box", container=False)
                send_btn = gr.Button("Send", variant="primary", scale=1, elem_id="send-btn")
            signout_btn = gr.Button("Sign out", size="sm", elem_id="signout-btn")
        timer = gr.Timer(ctl.poll_seconds)
        outs = [state, signin_group, chat_group, error, chatbot, card, notice, *quick_btns, *chip_btns, opt_dd, pick_btn, box]
        signin_btn.click(h_signin, [code, truck, state], outs, api_name=False)
        outs_s = [*outs, send_btn]  # step 1 / step 2 also toggle the Send button
        for trig in (box.submit, send_btn.click):
            trig(begin_box, [box, state], outs_s, queue=False, api_name=False, show_progress="hidden") \
                .then(finish_send, [state], outs_s, api_name=False, show_progress="hidden")
        for i, b in enumerate(quick_btns):
            b.click(begin_label, [b, state], outs_s, queue=False, api_name=False, show_progress="hidden") \
                .then(finish_quick(i), [state], outs_s, api_name=False, show_progress="hidden")
        for i, b in enumerate(chip_btns):
            b.click(begin_label, [b, state], outs_s, queue=False, api_name=False, show_progress="hidden") \
                .then(finish_chip(i), [state], outs_s, api_name=False, show_progress="hidden")
        pick_btn.click(begin_label, [opt_dd, state], outs_s, queue=False, api_name=False, show_progress="hidden") \
            .then(finish_pick, [opt_dd, state], outs_s, api_name=False, show_progress="hidden")
        signout_btn.click(h_signout, [state], outs, api_name=False)
        timer.tick(h_refresh, [state], outs, api_name=False, show_progress="hidden")
    return demo, SimpleNamespace(controller=ctl, signin=h_signin, refresh=h_refresh, send=h_send, quick=h_quick, chip=h_chip, pick=h_pick,
                                 signout=h_signout, render=render, outputs=outs,
                                 begin_box=begin_box, begin_label=begin_label, finish_send=finish_send,
                                 finish_quick=finish_quick, finish_chip=finish_chip, finish_pick=finish_pick)

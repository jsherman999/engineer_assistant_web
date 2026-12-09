// Ask mode: open-ended Q&A with Claude beside a real, unrestricted shell.
import {h, api, attempt, chatBox, viewTabs} from "./ui.js";
import {app} from "./state.js";
import {TermPane} from "./term.js";

export function askView() {
  const chat = chatBox({
    placeholder: "Ask about Linux, the shell, coding, or this computer…",
    empty: [h("strong", "Ask anything."),
            h("p", "Claude can run read-only commands on this computer to answer with real values — try “what's this computer's IP address?” Every command it runs is shown here."),
            h("p", "The shell is yours: a full terminal on this machine for trying things out. On a phone it is under the Shell tab.")],
    async onSend(text) {
      chat.add("user", text);
      const reply = chat.add("assistant", "");
      await attempt(() => api.stream("/api/ask", {text}, (ev) => { if (ev.t === "text") reply.append(ev.v); }));
    },
  });
  chat.load(app.state.ask_messages);
  if (app.state.busy.asking) chat.add("assistant", "_Still answering in the background — reload in a moment to see it._");

  const pane = new TermPane("ask", {title: "Shell", green: true});
  const newChat = h("button", {title: "Start a fresh conversation", onclick: async () => {
    if (await attempt(() => api.post("/api/ask/clear"))) { app.state.ask_messages = []; chat.clear(); }
  }}, "New chat");

  const el = h("div.screen",
    h("div.split",
      h("section.pane.chat-pane", {"aria-label": "Chat"}, h("div.pane-bar", h("strong", "Ask Claude"), h("span.spacer"), newChat), chat.el),
      pane.el));
  el.append(viewTabs(el, [{id: "chat", label: "Chat"}, {id: "shell", label: "Shell"}]).el);
  return {el, mount: () => pane.mount(), dispose: () => pane.dispose()};
}

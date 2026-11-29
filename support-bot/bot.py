"""Fragment API support bot (@FragmentAPISupportBot) — relay pattern.

Users write to the bot; their messages are copied to the owner with a
header. The owner replies to a copied message and the reply is relayed
back to that user. State (update offset + reply map) persists in
state.json next to this file so restarts lose nothing.

Stdlib only. Token from token.txt next to this file (600).
"""
import json
import os
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
OWNER_ID = 1933392381
STATE_PATH = os.path.join(HERE, "state.json")

with open(os.path.join(HERE, "token.txt")) as f:
    TOKEN = f.read().strip()
API = f"https://api.telegram.org/bot{TOKEN}"

WELCOME = (
    "Welcome to Fragment API Support.\n\n"
    "Send your question or problem here as a message — it will be "
    "forwarded to our team, and the reply will arrive in this chat.\n\n"
    "Docs: https://fragment.mboxcommunity.org/docs.html"
)
OWNER_HELP = (
    "Support inbox.\n"
    "Reply to any forwarded message to answer that user.\n"
    "Your replies are delivered from the bot, not your account."
)
SENT_OK = "Message sent. We'll reply here."


def call(method, payload, timeout=35):
    req = urllib.request.Request(
        f"{API}/{method}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def load_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return {"offset": 0, "reply_map": {}}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)


def user_header(user):
    name = " ".join(x for x in [user.get("first_name"),
                                user.get("last_name")] if x)
    un = user.get("username")
    return f"— from {name}" + (f" (@{un})" if un else "") + \
        f" · id {user['id']}"


def handle(msg, state):
    chat_id = msg["chat"]["id"]
    user = msg.get("from", {})
    text = msg.get("text") or ""

    if chat_id == OWNER_ID:
        reply = msg.get("reply_to_message")
        if reply and str(reply["message_id"]) in state["reply_map"]:
            target = state["reply_map"][str(reply["message_id"])]
            try:
                call("copyMessage", {
                    "chat_id": target,
                    "from_chat_id": OWNER_ID,
                    "message_id": msg["message_id"],
                })
            except Exception as e:
                call("sendMessage", {"chat_id": OWNER_ID,
                                     "text": f"Delivery failed: {e}"})
            return
        if text.startswith("/start"):
            call("sendMessage", {"chat_id": OWNER_ID, "text": OWNER_HELP})
        return

    # regular user
    if text.startswith("/start"):
        call("sendMessage", {"chat_id": chat_id, "text": WELCOME})
        return
    copied = call("copyMessage", {
        "chat_id": OWNER_ID,
        "from_chat_id": chat_id,
        "message_id": msg["message_id"],
    })
    mid = copied["result"]["message_id"]
    state["reply_map"][str(mid)] = chat_id
    # keep the map bounded (last ~500 conversations entries)
    if len(state["reply_map"]) > 500:
        for k in list(state["reply_map"])[:100]:
            del state["reply_map"][k]
    call("sendMessage", {
        "chat_id": OWNER_ID,
        "text": user_header(user),
        "reply_to_message_id": mid,
    })
    call("sendMessage", {"chat_id": chat_id, "text": SENT_OK})
    save_state(state)


def main():
    state = load_state()
    print("support bot started", flush=True)
    while True:
        try:
            res = call("getUpdates", {
                "offset": state["offset"], "timeout": 25,
                "allowed_updates": ["message"],
            }, timeout=35)
            for upd in res.get("result", []):
                state["offset"] = upd["update_id"] + 1
                msg = upd.get("message")
                if msg:
                    try:
                        handle(msg, state)
                    except Exception as e:
                        print("handle error:", e, flush=True)
                save_state(state)
        except Exception as e:
            print("poll error:", e, flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()

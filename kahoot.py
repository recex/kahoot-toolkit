#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KAHOOT TOOLKIT — suite de bots pra Kahoot (7 funções)

  1. flood  <PIN>   → enche o lobby de bots
  2. answer <PIN>   → entra e responde as questões corretamente
  3. guess  <PIN>   → entra e chuta respostas aleatórias
  4. spy    <PIN>   → observa a partida e loga as respostas corretas
  5. scan   [range] → procura jogos abertos por PIN
  6. info   <PIN>   → checa se o jogo existe
  7. names  [n]     → gera nomes aleatórios de bot (offline)

Uso:
  python3 kahoot.py flood 1234567 --bots 50
  python3 kahoot.py answer 1234567 --bots 3 --delay 1.5 --prefix ace
  python3 kahoot.py guess 1234567 --bots 5
  python3 kahoot.py spy 1234567 --nick espião
  python3 kahoot.py scan --start 100000 --end 200000 --threads 200
  python3 kahoot.py info 1234567
  python3 kahoot.py names --count 20

Deps: pip install -r requirements.txt  (requests, websocket-client)
"""
import argparse
import base64
import json
import random
import re
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import requests
import websocket

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")

LOCK = threading.Lock()
BANNER = r"""
 ██╗  ██╗ █████╗ ██╗  ██╗ ██████╗  ██████╗ ████████╗    ████████╗ ██████╗  ██████╗ ██╗
 ██║ ██╔╝██╔══██╗██║  ██║██╔═══██╗██╔═══██╗╚══██╔══╝    ╚══██╔══╝██╔═══██╗██╔═══██╗██║
 █████╔╝ ███████║███████║██║   ██║██║   ██║   ██║          ██║   ██║   ██║██║   ██║██║
 ██╔═██╗ ██╔══██║██╔══██║██║   ██║██║   ██║   ██║          ██║   ██║   ██║██║   ██║██║
 ██║  ██╗██║  ██║██║  ██║╚██████╔╝╚██████╔╝   ██║          ██║   ╚██████╔╝╚██████╔╝███████╗
 ╚═╝  ╚═╝╚═╝  ╚═╝╚═╝  ╚═╝ ╚═════╝  ╚═════╝    ╚═╝          ╚═╝    ╚═════╝  ╚═════╝ ╚══════╝
"""

# wordlists pro gerador de nomes (função 7)
ADJ = ["ace", "ninja", "ghost", "turbo", "mega", "ultra", "hyper", "neon",
       "cyber", "dark", "fast", "lucky", "mighty", "silent", "crazy", "frost",
       "golden", "iron", "laser", "mad", "wild", "swift", "royal", "atomic"]
NOUN = ["bot", "wolf", "falcon", "storm", "blade", "shadow", "dragon", "pixel",
        "rider", "panda", "tiger", "viper", "comet", "hunter", "king", "ninja",
        "pilot", "raven", "spark", "flash", "gamer", "snake", "eagle", "rocket"]


def log(nick, msg):
    with LOCK:
        print(f"[{nick}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# Session + challenge solver
# ---------------------------------------------------------------------------

def get_session(pin):
    """Passo 1: obtém session token (header) + challenge (JS) + gameserver."""
    url = f"https://kahoot.it/reserve/session/{pin}/?{int(time.time() * 1000)}"
    r = requests.get(url, headers={"User-Agent": UA}, timeout=10)
    r.raise_for_status()
    token = r.headers.get("x-kahoot-session-token")
    server = r.headers.get("x-kahoot-gameserver", "https://play.kahoot.it")
    return token, r.json().get("challenge", ""), server


def _safe_eval(expr):
    """Avalia só aritmética simples do offset (nunca executa JS arbitrário)."""
    expr = re.sub(r"[^0-9+\-*/().]", "", expr).strip()
    if not expr:
        raise ValueError("offset vazio/inválido no challenge")
    return eval(expr, {"__builtins__": {}}, {})


def solve_challenge(encrypted_token, challenge):
    """Passo 2: decripta o session token -> comet token.

    Formato atual do challenge:
      decode.call(this, '<message>'); ... var offset = <expr>; ...
      return _.replace(message, /./g, function(char, position) {
        return String.fromCharCode((((char.charCodeAt(0)*position)+ offset) % 77) + 48);
      });

    A função decode gera uma CHAVE a partir da message; essa chave é XORada
    com o TOKEN do header (x-kahoot-session-token) após base64-decode.
    """
    m = re.search(r"decode\.call\(this,\s*'([^']+)'", challenge)
    if not m:
        raise ValueError("'message' não encontrado no challenge")
    message = m.group(1)

    m = re.search(r"offset\s*=\s*(.*?);", re.sub(r"\s+", " ", challenge))
    if not m:
        raise ValueError("offset não encontrado no challenge")
    offset = _safe_eval(m.group(1))

    # mesma transformação do JS do Kahoot: gera a chave a partir da message
    key = "".join(chr((ord(c) * i + offset) % 77 + 48)
                  for i, c in enumerate(message))

    # token do HEADER decodificado + XOR com a chave
    raw = base64.b64decode(encrypted_token).decode("utf-8")
    token = "".join(chr(ord(c) ^ ord(key[i % len(key)]))
                    for i, c in enumerate(raw))

    if len(token) < 20 or any(ord(c) < 32 or ord(c) > 126 for c in token):
        raise ValueError("token decriptado parece inválido — Kahoot mudou o challenge")
    return urllib.parse.quote(token, safe="")


# ---------------------------------------------------------------------------
# Bot (Bayeux/CometD sobre WebSocket)
# ---------------------------------------------------------------------------

MODES = ("flood", "answer", "guess", "spy")


class KahootBot:
    def __init__(self, pin, nick, comet_token, ws_host, mode="flood", delay=0.0):
        self.pin = str(pin)
        self.nick = nick
        self.comet_token = comet_token
        self.ws_host = ws_host
        self.mode = mode            # flood | answer | guess | spy
        self.delay = delay          # atraso aleatório antes de responder
        self.client_id = None
        self.msg_id = 1
        self.ack = 1
        self.running = True

    # ---- transporte ----
    def send(self, payload):
        self.ws.send(json.dumps(payload))

    def recv(self, timeout=30):
        self.ws.settimeout(timeout)
        return json.loads(self.ws.recv())

    def next_id(self):
        i = str(self.msg_id)
        self.msg_id += 1
        return i

    # ---- bayeux ----
    def handshake(self):
        self.send([{
            "advice": {"interval": 0, "timeout": 60000},
            "channel": "/meta/handshake",
            "ext": {"ack": True,
                    "timesync": {"l": 0, "o": 0, "tc": int(time.time() * 1000)}},
            "id": self.next_id(),
            "minimumVersion": "1.0",
            "supportedConnectionTypes": ["websocket"],
            "version": "1.0",
        }])
        for m in self.recv():
            if m.get("channel") == "/meta/handshake" and m.get("successful"):
                self.client_id = m["clientId"]
                return
        raise RuntimeError("handshake falhou")

    def subscribe(self, channel):
        self.send([{
            "channel": "/meta/subscribe",
            "clientId": self.client_id,
            "subscription": channel,
            "id": self.next_id(),
            "ext": {"ack": True},
        }])
        self.recv()

    def heartbeat(self):
        self.send([{
            "channel": "/meta/connect",
            "clientId": self.client_id,
            "connectionType": "websocket",
            "id": self.next_id(),
            "ext": {"ack": self.ack,
                    "timesync": {"l": 0, "o": 0, "tc": int(time.time() * 1000)}},
        }])
        self.ack += 1

    # ---- app layer ----
    def controller(self, content: dict, data_id=45):
        self.send([{
            "channel": "/service/controller",
            "clientId": self.client_id,
            "data": {
                "gameid": self.pin,
                "type": "message",
                "host": "kahoot.it",
                "id": data_id,
                "content": json.dumps(content),
            },
            "id": self.next_id(),
            "ext": {"ack": True},
        }])

    def login(self):
        self.controller({
            "type": "login",
            "name": self.nick,
            "gameid": self.pin,
            "content": {"device": {"userAgent": UA,
                                   "screen": {"width": 1920, "height": 1080}}},
        })

    def namerator_ack(self):
        self.controller({"usingNamerator": False}, data_id=16)

    # ---- lógica de questão (answer / guess / spy) ----
    def on_question(self, content: dict):
        qtype = content.get("type", "quiz")
        qi = content.get("questionIndex", content.get("gameBlockIndex"))
        choices = content.get("choices") or []
        correct = [i for i, c in enumerate(choices) if c.get("correct")]

        # spy: só observa, nunca responde
        if self.mode == "spy":
            question = (content.get("question")
                        or content.get("questionText")
                        or "(sem texto)")
            log(self.nick, f"❓ questão {qi}: {question}")
            if choices:
                for i, c in enumerate(choices):
                    mark = "✓" if c.get("correct") else " "
                    log(self.nick, f"    [{mark}] {i} → {c.get('answer')}")
            elif correct:
                log(self.nick, f"    ✔ correta(s): {correct}")
            return

        if not correct:
            if self.mode == "guess":
                correct = [random.randrange(content.get("numberOfChoices") or 4)]
            else:
                log(self.nick, f"[?] questão {qi}: sem flag correct — pulada")
                return

        if self.delay:
            time.sleep(random.uniform(0, self.delay))

        if qtype == "multiple_select_quiz":
            self.controller({"type": "multiple_select_quiz",
                             "choice": correct, "questionIndex": qi}, data_id=6)
        else:
            self.controller({"choice": correct[0], "questionIndex": qi}, data_id=45)
        verb = "chutou" if self.mode == "guess" else "respondeu"
        log(self.nick, f"✔ questão {qi} -> {correct} ({verb})")

    def handle_event(self, content: dict):
        t = content.get("type")
        if t == "loginResponse":
            if content.get("error"):
                log(self.nick, f"[!] login recusado: {content.get('description')}")
                self.running = False
            else:
                self.namerator_ack()
                log(self.nick, "no lobby ✔")
        elif self.mode == "flood":
            return
        elif t == "startQuiz":
            log(self.nick, f"🎮 quiz: {content.get('quizName')} "
                           f"({content.get('numberOfQuestions')} questões)")
        elif t in ("quiz", "multiple_select_quiz", "true_false"):
            self.on_question(content)
        elif t == "gameOver":
            log(self.nick, f"🏁 fim — rank {content.get('rank')} / "
                           f"{content.get('totalScore')} pts")
            self.running = False

    # ---- main loop ----
    def run(self):
        try:
            self.ws = websocket.create_connection(
                f"{self.ws_host}/cometd/{self.pin}/{self.comet_token}",
                origin="https://kahoot.it", timeout=30)
            self.handshake()
            for ch in ("/service/controller", "/service/player", "/service/status"):
                self.subscribe(ch)
            self.heartbeat()
            self.login()

            while self.running:
                try:
                    messages = self.recv(timeout=15)
                except websocket.WebSocketTimeoutException:
                    self.heartbeat()
                    continue
                except Exception:
                    break
                for m in messages:
                    ch = m.get("channel")
                    if ch == "/meta/connect":
                        if m.get("successful"):
                            self.heartbeat()
                    elif ch in ("/service/player", "/service/controller"):
                        data = m.get("data") or {}
                        try:
                            content = json.loads(data.get("content", "{}"))
                        except Exception:
                            continue
                        self.handle_event(content)
        except Exception as e:
            log(self.nick, f"[x] {e}")
        finally:
            ws = getattr(self, "ws", None)
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass


def spawn(pin, nick, mode, delay):
    try:
        token, challenge, server = get_session(pin)
        comet = solve_challenge(token, challenge)
        host = server.replace("https://", "wss://")
        KahootBot(pin, nick, comet, host, mode, delay).run()
    except Exception as e:
        log(nick, f"[x] {e}")


def hold_forever():
    """Mantém o processo vivo até Ctrl+C (pros bots em thread)."""
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[+] encerrando.")


# ---------------------------------------------------------------------------
# Comandos (7)
# ---------------------------------------------------------------------------

def cmd_flood(args):
    print(BANNER)
    print(f"[+] flood: {args.bots} bots -> PIN {args.pin}\n")
    for i in range(args.bots):
        nick = f"{args.prefix}{random.randint(1000, 9999)}"
        threading.Thread(target=spawn,
                         args=(args.pin, nick, "flood", 0.0),
                         daemon=True).start()
        time.sleep(0.15)
    print("[+] bots lançados. Ctrl+C pra encerrar.")
    hold_forever()


def cmd_answer(args):
    print(BANNER)
    print(f"[+] answer bot: {args.bots} bot(s) -> PIN {args.pin}"
          f"{' (atraso ' + str(args.delay) + 's)' if args.delay else ''}\n")
    for i in range(args.bots):
        nick = f"{args.prefix}{random.randint(100, 999)}"
        threading.Thread(target=spawn,
                         args=(args.pin, nick, "answer", args.delay),
                         daemon=True).start()
        time.sleep(0.2)
    hold_forever()


def cmd_guess(args):
    print(BANNER)
    print(f"[+] guess bot: {args.bots} bot(s) chutando -> PIN {args.pin}\n")
    for i in range(args.bots):
        nick = f"{args.prefix}{random.randint(100, 999)}"
        threading.Thread(target=spawn,
                         args=(args.pin, nick, "guess", args.delay),
                         daemon=True).start()
        time.sleep(0.2)
    hold_forever()


def cmd_spy(args):
    print(BANNER)
    print(f"[+] spy: observando PIN {args.pin} como '{args.nick}'\n")
    spawn(args.pin, args.nick, "spy", 0.0)


def cmd_scan(args):
    print(BANNER)
    print(f"[+] escaneando PINs {args.start}-{args.end} "
          f"({args.threads} threads)\n")
    found = []

    def probe(pin):
        try:
            r = requests.get(
                f"https://kahoot.it/reserve/session/{pin}/?{int(time.time()*1000)}",
                headers={"User-Agent": UA}, timeout=6)
            if r.status_code == 200:
                with LOCK:
                    found.append(pin)
                    print(f"[+] JOGO ABERTO: {pin}", flush=True)
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=args.threads) as ex:
        ex.map(probe, range(args.start, args.end + 1))

    print(f"\n[+] scan completo — {len(found)} jogo(s) aberto(s): {found}")


def cmd_info(args):
    try:
        token, challenge, server = get_session(args.pin)
        comet = solve_challenge(token, challenge)
        print(f"[+] PIN {args.pin} está ABERTO ✔")
        print(f"    gameserver : {server}")
        print(f"    comet token: {comet[:24]}...")
    except Exception as e:
        print(f"[-] PIN {args.pin} não encontrado ou erro: {e}")


def cmd_names(args):
    print(BANNER)
    print(f"[+] {args.count} nome(s) gerado(s):\n")
    for _ in range(args.count):
        n = f"{args.prefix}{random.choice(ADJ)}{random.choice(NOUN)}{random.randint(10, 99)}"
        print(f"  {n}")


def main():
    p = argparse.ArgumentParser(
        prog="kahoot.py",
        description="KAHOOT TOOLKIT — 7 funções: flood, answer, guess, spy, "
                    "scan, info e names",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Exemplos:\n"
               "  python3 kahoot.py flood 1234567 --bots 50\n"
               "  python3 kahoot.py answer 1234567 --bots 3 --delay 1.5\n"
               "  python3 kahoot.py guess 1234567 --bots 5\n"
               "  python3 kahoot.py spy 1234567 --nick espião\n"
               "  python3 kahoot.py scan --start 100000 --end 200000\n"
               "  python3 kahoot.py info 1234567\n"
               "  python3 kahoot.py names --count 20")
    sub = p.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("flood", help="enche o lobby de bots")
    f.add_argument("pin", type=int)
    f.add_argument("--bots", type=int, default=50)
    f.add_argument("--prefix", default="bot")
    f.set_defaults(fn=cmd_flood)

    a = sub.add_parser("answer", help="responde as questões corretamente")
    a.add_argument("pin", type=int)
    a.add_argument("--bots", type=int, default=1)
    a.add_argument("--prefix", default="ace")
    a.add_argument("--delay", type=float, default=0.0,
                   help="atraso aleatório (s) antes de responder")
    a.set_defaults(fn=cmd_answer)

    g = sub.add_parser("guess", help="chuta respostas aleatórias")
    g.add_argument("pin", type=int)
    g.add_argument("--bots", type=int, default=1)
    g.add_argument("--prefix", default="lucky")
    g.add_argument("--delay", type=float, default=0.0)
    g.set_defaults(fn=cmd_guess)

    sp = sub.add_parser("spy", help="observa a partida e loga as corretas")
    sp.add_argument("pin", type=int)
    sp.add_argument("--nick", default="spy")
    sp.set_defaults(fn=cmd_spy)

    s = sub.add_parser("scan", help="procura jogos abertos por PIN")
    s.add_argument("--start", type=int, default=100000)
    s.add_argument("--end", type=int, default=999999)
    s.add_argument("--threads", type=int, default=200)
    s.set_defaults(fn=cmd_scan)

    i = sub.add_parser("info", help="checa se um PIN está aberto")
    i.add_argument("pin", type=int)
    i.set_defaults(fn=cmd_info)

    n = sub.add_parser("names", help="gera nomes aleatórios de bot (offline)")
    n.add_argument("--count", type=int, default=20)
    n.add_argument("--prefix", default="")
    n.set_defaults(fn=cmd_names)

    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    sys.exit(main())

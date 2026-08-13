#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KAHOOT TOOLKIT — suite de bots pra Kahoot
  flood  <PIN>   → enche o lobby de bots
  answer <PIN>   → entra e responde as questões corretamente
  scan   [range] → procura jogos abertos por PIN
  info   <PIN>   → checa se o jogo existe

Uso:
  python3 kahoot.py flood 1234567 --bots 50
  python3 kahoot.py answer 1234567 --bots 3 --delay 1.5 --prefix ace
  python3 kahoot.py scan --start 100000 --end 200000 --threads 200
  python3 kahoot.py info 1234567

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
DEBUG = False
BANNER = r"""
 ██╗  ██╗ █████╗ ██╗  ██╗ ██████╗  ██████╗ ████████╗    ████████╗ ██████╗  ██████╗ ██╗
 ██║ ██╔╝██╔══██╗██║  ██║██╔═══██╗██╔═══██╗╚══██╔══╝    ╚══██╔══╝██╔═══██╗██╔═══██╗██║
 █████╔╝ ███████║███████║██║   ██║██║   ██║   ██║          ██║   ██║   ██║██║   ██║██║
 ██╔═██╗ ██╔══██║██╔══██║██║   ██║██║   ██║   ██║          ██║   ██║   ██║██║   ██║██║
 ██║  ██╗██║  ██║██║  ██║╚██████╔╝╚██████╔╝   ██║          ██║   ╚██████╔╝╚██████╔╝███████╗
 ╚═╝  ╚═╝╚═╝  ╚═╝╚═╝  ╚═╝ ╚═════╝  ╚═════╝    ╚═╝          ╚═╝    ╚═════╝  ╚═════╝ ╚══════╝
"""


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


# ---------------------------------------------------------------------------
# Gabarito externo (via API do John Weeky — mesmo mecanismo do KaHoax)
# ---------------------------------------------------------------------------

GABARITO_API = "https://damp-leaf-16aa.johnwee.workers.dev/api-proxy/{qid}"


def fetch_gabarito(quiz_id):
    """Baixa o gabarito do quiz pelo Quiz ID.

    Retorna lista de dicts: {type, answers: [indices corretos]} na ordem das
    questões, igual ao KaHoax (a resposta correta é onde choice.correct == True).
    """
    url = GABARITO_API.format(qid=urllib.parse.quote(str(quiz_id), safe=""))
    r = requests.get(url, headers={"User-Agent": UA}, timeout=15)
    r.raise_for_status()
    data = r.json()
    questions = []
    for q in data.get("questions", []):
        qtype = q.get("type", "quiz")
        answers = []
        if qtype in ("quiz", "multiple_select_quiz", "true_false"):
            for i, ch in enumerate(q.get("choices") or []):
                if ch.get("correct"):
                    answers.append(i)
        elif qtype == "open_ended":
            answers = [ch.get("answer") for ch in (q.get("choices") or [])]
        questions.append({"type": qtype, "answers": answers})
    return questions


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

class KahootBot:
    def __init__(self, pin, nick, comet_token, ws_host,
                 answer=False, delay=0.0, guess=False, gabarito=None):
        self.pin = str(pin)
        self.nick = nick
        self.comet_token = comet_token
        self.ws_host = ws_host
        self.answer = answer          # modo answer bot
        self.delay = delay            # atraso aleatório antes de responder
        self.guess = guess            # chuta se não achar a correta
        self.gabarito = gabarito      # lista de {type, answers} por questão (ou None)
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

    # ---- answer bot ----
    def answer_question(self, content: dict):
        qtype = content.get("type", "quiz")
        qi = content.get("questionIndex", content.get("gameBlockIndex"))

        # Fonte das respostas: gabarito externo (prioridade) > flag do servidor > chute
        correct = None
        if self.gabarito is not None:
            if 0 <= qi < len(self.gabarito):
                answers = self.gabarito[qi].get("answers") or []
                if answers:
                    correct = answers
                    log(self.nick, f"🎯 questão {qi}: resposta do GABARITO")
                else:
                    log(self.nick, f"[?] questão {qi}: sem resposta no gabarito")
            else:
                log(self.nick, f"[?] questão {qi}: fora do índice do gabarito")

        if correct is None:
            choices = content.get("choices") or []
            correct = [i for i, c in enumerate(choices) if c.get("correct")]

        if not correct:
            if self.guess:
                correct = [random.randrange(content.get("numberOfChoices") or 4)]
                log(self.nick, f"?? questão {qi}: chutando {correct}")
            else:
                log(self.nick, f"[?] questão {qi}: sem resposta — pulada")
                return

        if self.delay:
            time.sleep(random.uniform(0, self.delay))

        if qtype == "multiple_select_quiz":
            self.controller({"type": "multiple_select_quiz",
                             "choice": correct, "questionIndex": qi}, data_id=6)
        else:
            self.controller({"choice": correct[0], "questionIndex": qi}, data_id=45)
        log(self.nick, f"✔ questão {qi} -> {correct}")

    def handle_event(self, content: dict):
        t = content.get("type")
        if t == "loginResponse":
            if content.get("error"):
                log(self.nick, f"[!] login recusado: {content.get('description')}")
                self.running = False
            else:
                self.namerator_ack()
                log(self.nick, "no lobby ✔")
        elif not self.answer:
            return
        elif t == "startQuiz":
            log(self.nick, f"🎮 quiz: {content.get('quizName')} "
                           f"({content.get('numberOfQuestions')} questões)")
        elif t in ("quiz", "multiple_select_quiz", "true_false"):
            self.answer_question(content)
        elif t == "gameOver":
            log(self.nick, f"🏁 fim — rank {content.get('rank')} / "
                           f"{content.get('totalScore')} pts")
            self.running = False

    # ---- main loop ----
    def run(self):
        try:
            if DEBUG:
                log(self.nick, "conectando websocket...")
            self.ws = websocket.create_connection(
                f"{self.ws_host}/cometd/{self.pin}/{self.comet_token}",
                origin="https://kahoot.it", timeout=30)
            if DEBUG:
                log(self.nick, "websocket conectado")
            self.handshake()
            if DEBUG:
                log(self.nick, f"handshake ok — clientId={self.client_id}")
            for ch in ("/service/controller", "/service/player", "/service/status"):
                self.subscribe(ch)
            if DEBUG:
                log(self.nick, "subscriptions ok")
            self.heartbeat()
            if DEBUG:
                log(self.nick, "login enviado")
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
                    if DEBUG:
                        log(self.nick, f"<- {json.dumps(m)[:220]}")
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


def spawn(pin, nick, answer, delay, guess, gabarito=None):
    try:
        token, challenge, server = get_session(pin)
        comet = solve_challenge(token, challenge)
        host = server.replace("https://", "wss://")
        KahootBot(pin, nick, comet, host, answer, delay, guess, gabarito).run()
    except Exception as e:
        log(nick, f"[x] {e}")


# ---------------------------------------------------------------------------
# Comandos
# ---------------------------------------------------------------------------

def cmd_flood(args):
    print(BANNER)
    print(f"[+] flood: {args.bots} bots -> PIN {args.pin}\n")
    for i in range(args.bots):
        nick = f"{args.prefix}{random.randint(1000, 9999)}"
        threading.Thread(target=spawn,
                         args=(args.pin, nick, False, 0.0, False),
                         daemon=True).start()
        time.sleep(0.15)
    print("[+] bots lançados. Ctrl+C pra encerrar.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[+] encerrando.")


def cmd_answer(args):
    print(BANNER)
    print(f"[+] answer bot: {args.bots} bot(s) -> PIN {args.pin}"
          f"{' (modo chute)' if args.guess else ''}\n")

    gabarito = None
    if args.quiz:
        print(f"[+] baixando gabarito do Quiz ID {args.quiz} ...")
        try:
            gabarito = fetch_gabarito(args.quiz)
            if gabarito:
                print(f"[+] gabarito ok — {len(gabarito)} questão(ões) carregada(s)\n")
            else:
                print("[-] gabarito vazio — vou tentar responder pela flag do servidor\n")
        except Exception as e:
            print(f"[-] não consegui baixar o gabarito: {e}")
            print("    vou tentar responder pela flag do servidor\n")

    for i in range(args.bots):
        nick = f"{args.prefix}{random.randint(100, 999)}"
        threading.Thread(target=spawn,
                         args=(args.pin, nick, True, args.delay, args.guess, gabarito),
                         daemon=True).start()
        time.sleep(0.2)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[+] encerrando.")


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


def main():
    p = argparse.ArgumentParser(
        prog="kahoot.py",
        description="KAHOOT TOOLKIT — flood de lobby, answer bot e scanner",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Exemplos:\n"
               "  python3 kahoot.py flood 1234567 --bots 50\n"
               "  python3 kahoot.py answer 1234567 --bots 3 --delay 1.5\n"
               "  python3 kahoot.py scan --start 100000 --end 200000\n"
               "  python3 kahoot.py info 1234567")
    p.add_argument("--debug", action="store_true",
                   help="mostra cada mensagem WebSocket (diagnóstico)")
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
    a.add_argument("--guess", action="store_true",
                   help="chutar se a correta não for encontrada")
    a.add_argument("--quiz", default=None,
                   help="Quiz ID (UUID) pra baixar o gabarito e responder sem depender da flag do servidor")
    a.set_defaults(fn=cmd_answer)

    s = sub.add_parser("scan", help="procura jogos abertos por PIN")
    s.add_argument("--start", type=int, default=100000)
    s.add_argument("--end", type=int, default=999999)
    s.add_argument("--threads", type=int, default=200)
    s.set_defaults(fn=cmd_scan)

    i = sub.add_parser("info", help="checa se um PIN está aberto")
    i.add_argument("pin", type=int)
    i.set_defaults(fn=cmd_info)

    args = p.parse_args()
    global DEBUG
    DEBUG = args.debug
    args.fn(args)


if __name__ == "__main__":
    sys.exit(main())

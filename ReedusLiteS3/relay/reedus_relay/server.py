"""the relay's front door: one websockets server on Railway's $PORT.

    wss://<relay>/lite    Reedus Lite (S3) devices. hello carries the device token, or asks
                          to pair: the relay shows a 6-digit code on Lite's face
    wss://<relay>/app     the website: sign in first (auth / setup / join / redeem / owner),
                          then {"id","action",…}
    GET /                 the website (ReedusLiteS3/web)
    GET /relay.json       is this relay set up yet, does setup need a code
    GET /health           Railway's health check

see ReedusLiteS3/PROTOCOL.md for every action.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
import threading
import time
from http import HTTPStatus
from typing import Callable, Dict, Optional

from reedus_relay import accounts, config, listening, memory, meter, speech
from reedus_relay.session import Session

INVITE_TTL_S = 7 * 86400
LOGIN_TTL_S = 10 * 60
PAIR_REFRESH_S = 20.0
_MAX_BAD_CODES = 6          # wrong codes per connection before it's dropped
ART_MAX_FRAMES = 32         # a drawing / animation from the app (firmware face.cpp keeps 32)
ART_FRAME_BYTES = 16 * 16 * 3


class Hub:
    def __init__(self, voice_factory: Optional[Callable] = None, session_kwargs: Optional[dict] = None):
        self.sessions: Dict[str, Session] = {}
        self.pairing: Dict[str, dict] = {}       # 6-digit code -> a Lite waiting to be paired
        self.apps: Dict[str, int] = {}           # account -> how many apps are open on it
        self._voice_factory = voice_factory
        self.session_kwargs = session_kwargs or {}
        self.started = time.time()
        self._bad_codes: list = []               # times of wrong codes, relay-wide (throttle)
        self.firmware: Dict[str, dict] = {}      # uploaded firmware images (in memory, an hour)
        self.fw_links: Dict[str, dict] = {}      # one-time-ish download links handed to Lites

    def voice(self, prefs: Optional[dict] = None):
        """The voice an account picked in the app (voice, speed, Quality/Fast model). This
        used to take no prefs, so the session's call with them failed over to the default
        voice and the app's choice never reached the Lite."""
        if self._voice_factory is not None:
            try:
                return self._voice_factory(prefs)
            except TypeError:                     # a factory that takes no prefs (tests)
                return self._voice_factory()
        return speech.voice_for(prefs)            # one client per (voice, speed, model)

    def app_open(self, aid: str) -> bool:
        return self.apps.get(aid, 0) > 0

    def account_sessions(self, aid: str):
        return [s for s in list(self.sessions.values()) if s.aid == aid]

    def push_bulletin(self, aid: str) -> None:
        for s in self.account_sessions(aid):
            s.send_bulletin()

    def refresh_account(self, aid: str) -> None:
        acc = accounts.account(aid)
        if not acc:
            return
        for s in self.account_sessions(aid):
            s.account = acc
            s.brain.refresh_account(acc)

    # ---------- devices ----------
    async def device(self, ws) -> None:
        try:
            hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=8.0))
        except Exception:                                        # noqa: BLE001
            await ws.close(4000, "expected hello")
            return
        if hello.get("type") != "hello":
            await ws.close(4000, "expected hello")
            return
        token = str(hello.get("token") or "")
        dev = await asyncio.to_thread(accounts.device_for_token, token) if token else None
        if not dev:
            if hello.get("pair") or "pair" in (hello.get("caps") or []):
                if token:       # removed from its account (or a new database): forget the old token
                    await ws.send(json.dumps({"type": "unpaired"}))
                await self.pair_wait(ws, hello)
                return
            await ws.close(4001, "bad token")
            return
        if int(hello.get("rate") or config.RATE) != config.RATE:
            await ws.close(4002, f"rate must be {config.RATE}")
            return
        acc = await asyncio.to_thread(accounts.account, dev["account_id"])
        old = self.sessions.get(dev["id"])
        if old is not None:
            old.close()
            try:
                await old.ws.close(4003, "replaced")
            except Exception:                                    # noqa: BLE001
                pass
        session = Session(self, ws, dev, acc, hello, self.voice, **self.session_kwargs)
        self.sessions[dev["id"]] = session
        await asyncio.to_thread(accounts.touch, dev["id"])
        if (dev.get("settings") or {}).get("nap"):
            await asyncio.to_thread(accounts.set_device_settings, dev["id"], {"nap": False})
        print(f"[relay] {dev['name']} ({acc['name']}) connected, fw {hello.get('fw', '?')}", flush=True)
        await session.welcome()
        sender = asyncio.ensure_future(session.sender())
        chores = asyncio.ensure_future(session.housekeeping())
        try:
            async for frame in ws:
                if isinstance(frame, (bytes, bytearray, memoryview)):
                    session.on_frame(bytes(frame))
                else:
                    try:
                        session.on_text(json.loads(frame))
                    except ValueError:
                        pass
        except Exception as e:                                   # noqa: BLE001
            print(f"[relay] {dev['name']} link dropped: {type(e).__name__}", flush=True)
        finally:
            sender.cancel()
            chores.cancel()
            session.close()
            if self.sessions.get(dev["id"]) is session:
                del self.sessions[dev["id"]]
            await asyncio.to_thread(accounts.touch, dev["id"])
            print(f"[relay] {dev['name']} disconnected", flush=True)

    # ---------- pairing: a Lite with no token shows a code, the website claims it ----------
    def _new_pair_code(self) -> str:
        while True:
            code = f"{secrets.randbelow(10 ** 6):06d}"
            if code not in self.pairing:
                return code

    async def pair_wait(self, ws, hello: dict) -> None:
        code = self._new_pair_code()
        done = asyncio.get_running_loop().create_future()
        self.pairing[code] = {"ws": ws, "hello": hello, "done": done, "since": time.time()}
        print(f"[relay] a Lite is waiting to pair, code {code}", flush=True)

        async def drain():              # status, battery, a stray frame: ignored until it's paired
            async for _ in ws:
                pass

        reader = asyncio.ensure_future(drain())
        try:
            while not done.done() and not reader.done():
                await ws.send(json.dumps({"type": "pair", "code": code}))
                await ws.send(json.dumps({"type": "glance", "card": "text",
                                          "text": f"PAIR CODE {code}", "hold": PAIR_REFRESH_S + 5}))
                await asyncio.wait([done, reader], timeout=PAIR_REFRESH_S,
                                   return_when=asyncio.FIRST_COMPLETED)
            if done.done():
                dev, token = done.result()
                await ws.send(json.dumps({"type": "paired", "token": token, "name": dev["name"],
                                          "device": dev["id"]}))
                await asyncio.sleep(0.5)
                await ws.close(4004, "paired, reconnect with your token")
        except Exception:                                        # noqa: BLE001
            pass
        finally:
            reader.cancel()
            if self.pairing.get(code, {}).get("done") is done:
                del self.pairing[code]

    def _throttled(self) -> bool:
        now = time.time()
        self._bad_codes = [t for t in self._bad_codes if now - t < 600]
        return len(self._bad_codes) >= 60

    def _bad_code(self) -> None:
        self._bad_codes.append(time.time())

    async def claim_pair(self, aid: str, code: str, name: str) -> dict:
        code = "".join(ch for ch in str(code or "") if ch.isdigit())
        if self._throttled():
            return {"error": "too many wrong codes, wait a few minutes"}
        entry = self.pairing.get(code)
        if not entry or entry["done"].done():
            self._bad_code()
            return {"error": "no Lite is showing that code. Check the digits on its face"}
        out = await asyncio.to_thread(accounts.create_device, aid, (name or "").strip()[:40] or "Reedus Lite")
        entry["done"].set_result((out["device"], out["token"]))
        print(f"[relay] {out['device']['name']} paired", flush=True)
        return {"ok": True, "device": out["device"]}

    # ---------- the website ----------
    async def app(self, ws) -> None:
        bad = 0
        while True:
            try:
                first = json.loads(await asyncio.wait_for(ws.recv(), timeout=120.0))
            except Exception:                                    # noqa: BLE001
                await ws.close(4000, "expected auth")
                return
            got = await self.sign_in(first)
            if got.get("ok"):
                break
            bad += 1
            await ws.send(json.dumps({"type": "auth.fail", "error": got.get("error") or "bad token"}))
            if first.get("type") == "auth" or bad >= _MAX_BAD_CODES:
                await ws.close(4001, "bad token")
                return
        acc, admin, token = got["account"], got["admin"], got.get("token") or ""
        hello = {"type": "auth.ok", "admin": admin, "owner": admin or accounts.is_owner(acc),
                 "account": _public_account(acc) if acc else None}
        if got.get("new_token"):
            hello["token"] = got["new_token"]      # the browser keeps this one
            token = got["new_token"]
        await ws.send(json.dumps(hello))
        from reedus_relay import funding
        funding.watch()             # maybe they're back from paying in another tab
        aid = acc["id"] if acc else ""
        self.apps[aid] = self.apps.get(aid, 0) + 1
        try:
            await self._app_requests(ws, acc, admin, token)
        finally:
            self.apps[aid] -= 1

    async def _app_requests(self, ws, acc: Optional[dict], admin: bool, token: str) -> None:
        async for raw in ws:
            try:
                req = json.loads(raw)
            except ValueError:
                continue
            try:
                if req.get("action") == "signout" and acc:
                    await asyncio.to_thread(accounts.drop_app_token, token)
                    out = {"ok": True}
                else:
                    out = await self.app_action(req, acc, admin)
            except Exception as e:                               # noqa: BLE001
                out = {"error": f"{type(e).__name__}: {e}"}
            out["id"] = req.get("id")
            await ws.send(json.dumps(out))
            if acc:
                acc = await asyncio.to_thread(accounts.account, acc["id"]) or acc

    async def sign_in(self, m: dict) -> dict:
        """The first message on /app. {"ok", "account", "admin", "new_token"?} or {"error"}.

            auth    {"token"}            an app token (or RELAY_ADMIN_TOKEN: admin tools)
            setup   {"name", "code"?}    a brand-new relay: the first account, its owner
            owner   {"code"}             the owner, signing in with RELAY_ADMIN_TOKEN
            join    {"invite", "name"}   someone the owner invited makes their account
            redeem  {"code"}             a 6-digit code from a browser that's already signed in
        """
        kind = m.get("type") or ""
        if kind == "auth":
            token = str(m.get("token") or "")
            if config.ADMIN_TOKEN and hmac.compare_digest(token, config.ADMIN_TOKEN):
                return {"ok": True, "account": None, "admin": True}
            acc = await asyncio.to_thread(accounts.account_for_token, token)
            if not acc:
                return {"error": "this browser's sign-in isn't valid any more, sign in again"}
            return {"ok": True, "account": acc, "admin": False, "token": token}
        if self._throttled():
            return {"error": "too many wrong codes, wait a few minutes"}
        if kind == "setup":
            if await asyncio.to_thread(accounts.claimed):
                return {"error": "this relay is already set up, sign in instead"}
            if config.ADMIN_TOKEN and not hmac.compare_digest(str(m.get("code") or "").strip(),
                                                              config.ADMIN_TOKEN):
                self._bad_code()
                return {"error": "that setup code doesn't match RELAY_ADMIN_TOKEN on Railway"}
            name = str(m.get("name") or "").strip()[:40]
            if not name:
                return {"error": "type a name for your account"}
            out = await asyncio.to_thread(accounts.create_account, name, 0.0, True)
            token = await asyncio.to_thread(accounts.new_app_token, out["account"]["id"])
            print(f"[relay] set up by a new owner account", flush=True)
            return {"ok": True, "account": out["account"], "admin": False, "new_token": token}
        if kind == "owner":
            if not config.ADMIN_TOKEN or not hmac.compare_digest(str(m.get("code") or "").strip(),
                                                                 config.ADMIN_TOKEN):
                self._bad_code()
                return {"error": "wrong password (it's RELAY_ADMIN_TOKEN on Railway)"}
            acc = await asyncio.to_thread(accounts.owner_account)
            if not acc:
                return {"error": "this relay has no owner yet, set it up instead"}
            token = await asyncio.to_thread(accounts.new_app_token, acc["id"])
            return {"ok": True, "account": acc, "admin": False, "new_token": token}
        if kind == "join":
            inviter = await asyncio.to_thread(accounts.use_code, "invite", str(m.get("invite") or ""), True)
            if not inviter:
                self._bad_code()
                return {"error": "that invite link has expired or was already used. Ask for a new one"}
            name = str(m.get("name") or "").strip()[:40]
            if not name:
                return {"error": "type your name"}
            await asyncio.to_thread(accounts.use_code, "invite", str(m.get("invite") or ""))
            out = await asyncio.to_thread(accounts.create_account, name, 0.0, False)
            token = await asyncio.to_thread(accounts.new_app_token, out["account"]["id"])
            return {"ok": True, "account": out["account"], "admin": False, "new_token": token}
        if kind == "redeem":
            raw = "".join(ch for ch in str(m.get("code") or "") if ch.isdigit())
            if raw in self.pairing:
                return {"error": "that's the code on your Lite. Sign in first, then type it under "
                                 "Pair a Lite"}
            aid = await asyncio.to_thread(accounts.use_code, "login", raw)
            acc = await asyncio.to_thread(accounts.account, aid) if aid else None
            if not acc:
                self._bad_code()
                return {"error": "that code didn't work. Sign-in codes come from Settings on a "
                                 "device that's already signed in, and last 10 minutes"}
            token = await asyncio.to_thread(accounts.new_app_token, acc["id"])
            return {"ok": True, "account": acc, "admin": False, "new_token": token}
        return {"error": "sign in first"}

    async def app_action(self, req: dict, acc: Optional[dict], admin: bool) -> dict:
        a = req.get("action") or ""
        owner = admin or accounts.is_owner(acc)
        if a.startswith("setup."):
            return await asyncio.to_thread(self._setup, a, req, acc, owner)
        if admin:
            return await asyncio.to_thread(self._admin, a, req)
        # fresh every request: balance, billing and settings change behind this socket's back
        # (turns being charged, an auto top-up, another device)
        acc = await asyncio.to_thread(accounts.account, acc["id"]) or acc
        aid = acc["id"]
        if a == "pair":
            return await self.claim_pair(aid, req.get("code"), str(req.get("name") or ""))
        if a == "device.rename":
            dev = await asyncio.to_thread(accounts.device, req.get("device") or "")
            if not dev or dev["account_id"] != aid:
                return {"error": "no such device"}
            await asyncio.to_thread(accounts.rename_device, dev["id"], str(req.get("name") or ""))
            return {"ok": True}
        if a == "device.remove":
            dev = await asyncio.to_thread(accounts.device, req.get("device") or "")
            if not dev or dev["account_id"] != aid:
                return {"error": "no such device"}
            await asyncio.to_thread(accounts.remove_device, dev["id"])
            s = self.sessions.get(dev["id"])
            if s:
                s.send({"type": "unpaired"})
                await asyncio.sleep(0.2)
                try:
                    await s.ws.close(4005, "removed")
                except Exception:                                # noqa: BLE001
                    pass
            return {"ok": True}
        if a == "login.code":
            code = await asyncio.to_thread(accounts.make_code, "login", aid, LOGIN_TTL_S, True)
            return {"code": code, "expires_in": int(LOGIN_TTL_S)}
        if a == "invite.create":
            if not owner:
                return {"error": "only the relay's owner can invite people"}
            code = await asyncio.to_thread(accounts.make_code, "invite", aid, INVITE_TTL_S)
            return {"code": code, "expires_in": int(INVITE_TTL_S)}
        if a == "members":
            if not owner:
                return {"error": "only the relay's owner can see everyone"}
            return {"members": await asyncio.to_thread(accounts.members)}
        if a == "credit.add":
            if not owner:
                return {"error": "only the relay's owner can add credit by hand"}
            try:
                usd = round(float(req.get("usd") or 0), 2)
            except (TypeError, ValueError):
                usd = 0
            if not 0 < usd <= 1000:
                return {"error": "pick an amount between $0.01 and $1000"}
            target = str(req.get("account") or aid)
            if not await asyncio.to_thread(accounts.account, target):
                return {"error": "no such account"}
            bal = await asyncio.to_thread(accounts.top_up, target, usd, "added by the owner")
            return {"ok": True, "balance": round(bal, 4)}
        if a == "models":
            from reedus_companion.cloud import llm, providers
            pid = str(req.get("provider") or "")
            if not providers.known(pid):
                return {"error": f"unknown provider {pid!r}"}
            rows = await asyncio.to_thread(llm.list_models, pid)
            err = next((r.get("error") for r in rows if r.get("error")), "")
            from reedus_relay import models_info
            return {"provider": pid, "models": models_info.annotate(pid, [r for r in rows if r.get("id")]),
                    "error_note": err}
        if a == "llm.probe":                   # the app's "Test speed" for one model
            from reedus_companion.cloud import providers
            from reedus_relay import models_info
            from reedus_relay.brain import usable
            pid, model = str(req.get("provider") or ""), str(req.get("model") or "").strip()
            if not providers.known(pid) or not model:
                return {"error": "pick a provider and a model first"}
            if not usable(pid):
                return {"error": f"this relay has no {providers.get(pid)['name']} key yet"}
            m = meter.Meter()

            def _probe():
                with meter.metering(m):
                    return models_info.probe(pid, model)
            try:
                out = await asyncio.to_thread(_probe)
            except Exception as e:                                   # noqa: BLE001
                return {"error": f"{model} didn't answer: {type(e).__name__}: {str(e)[:160]}"}
            if m.usd > 0:
                await asyncio.to_thread(accounts.charge, aid, m.usd, f"speed test: {m.summary()}")
            return {"ok": True, **out, "info": models_info.info(pid, model)}
        if a == "device.create":
            if not owner:
                return {"error": "only the relay's owner can add a Lite"}
            out = await asyncio.to_thread(accounts.create_device, aid, req.get("name") or "Reedus Lite")
            return {"device": out["device"], "token": out["token"],
                    "secrets_h": _secrets_h(out["token"], req.get("host") or "")}
        if a == "topup.start":
            from reedus_relay import funding
            auto = req.get("auto") if isinstance(req.get("auto"), dict) else None
            return await asyncio.to_thread(funding.start, acc, req.get("usd"), str(req.get("return_to") or ""),
                                           bool(req.get("save_card")), auto)
        if a == "billing.get":
            from reedus_relay import funding
            return funding.billing_status(acc)
        if a == "billing.set":
            from reedus_relay import funding
            return await asyncio.to_thread(funding.set_auto, acc, bool(req.get("enabled")),
                                           req.get("below"), req.get("amount"))
        if a == "billing.forget_card":
            from reedus_relay import funding
            return await asyncio.to_thread(funding.forget_card, acc)
        if a == "topup.confirm":
            from reedus_relay import funding
            return await asyncio.to_thread(funding.confirm, str(req.get("session") or ""), aid)
        if a == "status":
            return await asyncio.to_thread(self._status, acc)
        if a == "llm.set":
            from reedus_companion.cloud import llm_settings, providers
            from reedus_relay.brain import usable
            pid = req.get("provider") or ""
            if not providers.known(pid):
                return {"error": f"unknown provider {pid!r}"}
            if not usable(pid):
                return {"error": f"this relay has no {providers.get(pid)['name']} key yet"}
            model = (req.get("model") or "").strip() or llm_settings.model(pid)
            await asyncio.to_thread(accounts.set_account_settings, aid,
                                    {"llm": {"provider": pid, "model": model}})
            self.refresh_account(aid)
            return {"ok": True, "provider": pid, "model": model,
                    "label": providers.label(pid, model)}
        if a == "listen.set":
            cur = dict((acc.get("settings") or {}).get("listen") or {})
            if "patience" in req:
                if req["patience"] not in {p["id"] for p in listening.PATIENCE}:
                    return {"error": f"unknown patience {req['patience']!r}"}
                cur["patience"] = req["patience"]
            if "mode" in req:
                if req["mode"] not in {m["id"] for m in listening.MODES}:
                    return {"error": f"unknown mode {req['mode']!r}"}
                cur["mode"] = req["mode"]
            if "head" in req:
                if req["head"] not in {h["id"] for h in listening.HEAD}:
                    return {"error": f"unknown choice {req['head']!r}"}
                cur["head"] = req["head"]
            if "barge" in req:                 # his name over him: how sure, 0.50-0.90
                c = listening.valid_barge(req["barge"])
                if c is None:
                    return {"error": f"that goes from {int(listening.BARGE_MIN * 100)}% to "
                                     f"{int(listening.BARGE_MAX * 100)}%"}
                cur["barge"] = c
            if "chime" in req:
                cur["chime"] = bool(req["chime"])
            if "wake" in req:                  # how sure, 0.60-0.95
                c = listening.valid_cutoff(req["wake"])
                if c is None:
                    return {"error": f"the wake threshold goes from {int(listening.WAKE_MIN * 100)}% "
                                     f"to {int(listening.WAKE_MAX * 100)}%"}
                cur["wake"] = c
            await asyncio.to_thread(accounts.set_account_settings, aid, {"listen": cur})
            self.refresh_account(aid)
            acc2 = await asyncio.to_thread(accounts.account, aid)
            for s in self.account_sessions(aid):     # the S3s take the new settings straight away
                s.send({"type": "wake_cfg", **listening.device_cfg(acc2)})
            return {"ok": True, "listen": listening.public(acc2)}
        if a == "think.set":
            from reedus_relay.brain import THINK_CHOICES, THINK_IDS
            level = str(req.get("think") or "")
            if level not in THINK_IDS:
                return {"error": f"unknown thinking level {level!r}"}
            await asyncio.to_thread(accounts.set_account_settings, aid, {"think": level})
            self.refresh_account(aid)
            return {"ok": True, "think": level,
                    "label": next(c["label"] for c in THINK_CHOICES if c["id"] == level)}
        if a == "personality.set":
            from reedus_relay import personality
            if "voice" in req and not req.get("personality"):    # just the voice toggle
                on = bool(req.get("voice"))
                await asyncio.to_thread(accounts.set_account_settings, aid, {"personality_voice": on})
                self.refresh_account(aid)
                return {"ok": True, "voice": on, "preset": await asyncio.to_thread(self._preset, aid)}
            pid = str(req.get("personality") or "")
            if pid not in personality.IDS:
                return {"error": f"unknown personality {pid!r}"}
            patch = {"personality": pid}
            if "voice" in req:
                patch["personality_voice"] = bool(req.get("voice"))
            await asyncio.to_thread(accounts.set_account_settings, aid, patch)
            self.refresh_account(aid)
            for sess in self.account_sessions(aid):
                if hasattr(sess.brain, "set_mode"):
                    sess.brain.set_mode(pid)
            print(f"[relay] {aid}: personality -> {pid} (from the app)", flush=True)
            return {"ok": True, "personality": pid, "label": personality.get(pid)["label"],
                    "preset": await asyncio.to_thread(self._preset, aid)}
        if a == "memory.get":
            text, rev = await asyncio.to_thread(memory.bulletin, aid)
            turns = await asyncio.to_thread(memory.recent, aid, int(req.get("limit") or 30))
            return {"bulletin": text, "rev": rev, "recent": turns}
        if a == "memory.set":
            rev = await asyncio.to_thread(memory.set_bulletin, aid, str(req.get("bulletin") or ""))
            self.push_bulletin(aid)
            return {"ok": True, "rev": rev}
        if a == "memory.forget":
            await asyncio.to_thread(memory.forget_all, aid)
            self.push_bulletin(aid)
            return {"ok": True}
        if a.startswith("who."):              # people he knows by voice (not "voice.*": his own voice)
            return await self._voices(a, req, aid)
        if a == "device.set":
            did = req.get("device") or ""
            dev = await asyncio.to_thread(accounts.device, did)
            if not dev or dev["account_id"] != aid:
                return {"error": "no such device"}
            patch = {k: max(0, min(100, int(req[k]))) for k in ("volume", "brightness") if k in req}
            await asyncio.to_thread(accounts.set_device_settings, did, patch)
            s = self.sessions.get(did)
            if s:
                for k, v in patch.items():
                    s.send({"type": k, "level": v})
            return {"ok": True, **patch}
        if a.startswith(("device.expr", "device.look", "device.draw", "device.ota", "device.state",
                          "device.ring_off", "device.cal", "device.hush")):
            return await self._device_control(a, req, aid, owner)
        if a == "voices":
            out = await asyncio.to_thread(speech.list_voices)
            return {**out, "voice": (acc.get("settings") or {}).get("voice") or {},
                    "default": _default_voice(), "models": speech.VOICE_MODELS,
                    "model_default": speech.default_voice_model()}
        if a == "voice.preview":
            prefs = _voice_prefs(req)
            text = str(req.get("text") or "").strip()[:200] or \
                "Hey! Is this what I should sound like?"
            m = meter.Meter()
            with meter.metering(m):
                wav = await asyncio.to_thread(speech.preview_wav, prefs, text)
            if m.usd > 0:
                await asyncio.to_thread(accounts.charge, aid, m.usd, f"voice preview: {m.summary()}")
            import base64
            return {"ok": True, "wav": base64.b64encode(wav).decode(), "voice": prefs}
        if a == "voice.set":
            prefs = _voice_prefs(req)
            await asyncio.to_thread(accounts.set_account_settings, aid, {"voice": prefs})
            self.refresh_account(aid)
            return {"ok": True, "voice": prefs}
        if a == "glance.set":
            cur = dict((acc.get("settings") or {}).get("glance") or {})
            if "weather" in req:
                cur["weather"] = bool(req.get("weather"))
            if "place" in req:
                cur["place"] = str(req.get("place") or "").strip()[:80]
            if req.get("unit") in ("F", "C"):
                cur["unit"] = req["unit"]
            if "every" in req:                 # 0 = always (until his name); else every N s
                n = int(req.get("every") or 0)
                cur["every"] = 0 if n <= 0 else max(30, min(900, n))
            found = None
            if cur.get("place"):
                from reedus_relay import weather
                found = await asyncio.to_thread(weather.current, cur["place"], cur.get("unit") or "F")
                if not found:
                    return {"error": f"couldn't find the weather for {cur['place']!r}. Try a town "
                                     f"and state, like Blacksburg, VA"}
            await asyncio.to_thread(accounts.set_account_settings, aid, {"glance": cur})
            self.refresh_account(aid)
            for s in self.account_sessions(aid):
                s.next_glance = time.monotonic() + 1.0          # show it soon, so you can see it
                s.wx_next = 0.0
                s.idle_since = min(s.idle_since, time.monotonic() - 15.0)
            return {"ok": True, "glance": cur, "now": found}
        if a == "fw.upload":
            if not owner:
                return {"error": "only the relay's owner can update firmware"}
            return await asyncio.to_thread(self._fw_upload, req)
        if a == "fw.latest":
            if not owner:
                return {"error": "only the relay's owner can update firmware"}
            return await asyncio.to_thread(self._fw_latest)
        if a == "fw.check":
            if not owner:
                return {"error": "only the relay's owner can update firmware"}
            return await asyncio.to_thread(self._fw_check)
        if a == "ledger":
            return {"ledger": await asyncio.to_thread(accounts.ledger, aid, int(req.get("limit") or 50)),
                    "balance": await asyncio.to_thread(accounts.balance, aid)}
        if a == "chat":
            return await asyncio.to_thread(self._chat, acc, str(req.get("text") or ""))
        if a == "topup":
            return {"error": "use topup.start (Stripe Checkout), or ask the relay owner to top up"}
        return {"error": f"unknown action {a!r}"}

    # ---------- people he knows by voice (voices.py) ----------
    async def _voices(self, a: str, req: dict, aid: str) -> dict:
        from reedus_relay import voiceprint, voices

        async def mine() -> Optional[dict]:
            p = await asyncio.to_thread(voices.person, str(req.get("voice") or ""))
            return p if p and p["account_id"] == aid else None

        def lite() -> tuple:
            """(session, error): the Lite named in the request, or the only one online."""
            did = str(req.get("device") or "")
            live = self.account_sessions(aid)
            if did:
                s = self.sessions.get(did)
                if s is None or s.aid != aid:
                    return None, "that Lite is offline"
                return s, ""
            if not live:
                return None, "none of your Lites are online"
            if len(live) > 1:
                return None, "pick which Lite to use"
            return live[0], ""

        try:
            if a == "who.list":
                ready = await asyncio.to_thread(voiceprint.available)
                people = await asyncio.to_thread(voices.people, aid)
                heard = {s.did: {**s.info["speaker"], "device": s.device.get("name", "")}
                         for s in self.account_sessions(aid) if s.info.get("speaker")}
                return {"ok": True, "people": [voices.public(p) for p in people], "ready": ready,
                        "why": "" if ready else voiceprint.why_not(), "heard": heard,
                        "need_s": Session.ENROLL_NEED_S}
            if a == "who.add":
                p = await asyncio.to_thread(voices.add, aid, str(req.get("name") or ""),
                                            bool(req.get("me")))
                return {"ok": True, "person": voices.public(p)}
            if a == "who.hear":                # try a pronunciation in his voice before saving it
                say = voices.clean_say(str(req.get("say") or "")) or str(req.get("name") or "").strip()[:40]
                if not say:
                    return {"error": "type how it sounds first"}
                acc = await asyncio.to_thread(accounts.account, aid)
                prefs = (acc.get("settings") or {}).get("voice") or {}
                m = meter.Meter()

                def _hear():
                    with meter.metering(m):
                        return speech.preview_wav(prefs, f"Hey {say}! Did I say your name right?")
                try:
                    wav = await asyncio.to_thread(_hear)
                except Exception as e:                           # noqa: BLE001
                    return {"error": f"his voice didn't answer: {type(e).__name__}: {str(e)[:120]}"}
                if m.usd > 0:
                    await asyncio.to_thread(accounts.charge, aid, m.usd, f"name preview: {m.summary()}")
                import base64
                return {"ok": True, "wav": base64.b64encode(wav).decode(), "say": say}
            if a == "who.ipa":                 # a respelling turned into IPA by his brain
                acc = await asyncio.to_thread(accounts.account, aid)
                return await asyncio.to_thread(self._ipa, acc, str(req.get("name") or ""),
                                               str(req.get("say") or ""))
            if a == "who.teach.status":
                s, err = lite()
                if s is None:
                    return {"error": err}
                return {"ok": True, "enroll": s.info.get("enroll") or {}, "state": s.state}
            if a == "who.teach.cancel":
                s, err = lite()
                if s is None:
                    return {"error": err}
                return {"ok": True, "cancelled": s.enroll_cancel()}
            p = await mine()
            if p is None:
                return {"error": "no such person"}
            if a == "who.rename":
                await asyncio.to_thread(voices.rename, p["id"], str(req.get("name") or ""))
            elif a == "who.me":
                await asyncio.to_thread(voices.set_me, p["id"], bool(req.get("on", True)))
            elif a == "who.remove":
                await asyncio.to_thread(voices.remove, p["id"])
                return {"ok": True}
            elif a == "who.say":
                await asyncio.to_thread(voices.set_say, p["id"], str(req.get("say") or ""))
            elif a == "who.notes":
                rev = await asyncio.to_thread(voices.set_notes, p["id"], str(req.get("notes") or ""))
                return {"ok": True, "rev": rev, "person": voices.public(await asyncio.to_thread(voices.person, p["id"]))}
            elif a == "who.teach":
                s, err = lite()
                if s is None:
                    return {"error": err}
                err = s.enroll_start(p, reset=bool(req.get("reset")))
                if err:
                    return {"error": err}
                return {"ok": True, "device": s.did, "enroll": s.info.get("enroll") or {}}
            else:
                return {"error": f"unknown action {a!r}"}
            return {"ok": True, "person": voices.public(await asyncio.to_thread(voices.person, p["id"]))}
        except ValueError as e:
            return {"error": str(e)}

    def _ipa(self, acc: dict, name: str, say: str) -> dict:
        """'DAN-yul' -> '/ˈdænjəl/': the account's LLM writes the IPA (Inworld speaks IPA in
        slashes exactly), so a rough respelling becomes an exact pronunciation."""
        from reedus_relay import voices
        from reedus_relay.brain import Brain
        import re
        name, say = name.strip()[:40], say.strip().strip("/")[:80]
        if not (name or say):
            return {"error": "type the name or how it sounds first"}
        m = meter.Meter()
        msgs = [{"role": "system", "content":
                 "Convert a name's pronunciation to standard American English IPA for a text-to-speech "
                 "engine. Use only English IPA symbols, with a primary stress mark. Reply with the IPA "
                 "only: no slashes, no brackets, no explanation."},
                {"role": "user", "content": f"Name: {name or say}\nSounds like: {say or name}"}]
        try:
            with meter.metering(m):
                out = Brain(acc, {"id": "app", "name": "the website"}).backend().chat(
                    msgs, 60, use_adapter=False, tier="router", name="ipa")
        except Exception as e:                                   # noqa: BLE001
            return {"error": f"couldn't work it out: {type(e).__name__}: {str(e)[:120]}"}
        if m.usd > 0:
            accounts.charge(acc["id"], m.usd, f"name to IPA: {m.summary()}")
        first = next(iter((out or "").strip().splitlines()), "")
        ipa = re.sub(r"[\s`\"'\[\]/]+", "", first)
        if not ipa or len(ipa) > 60:
            return {"error": "that didn't come back as IPA; try a respelling instead"}
        return {"ok": True, "say": voices.clean_say(f"/{ipa}/")}

    # ---------- the face, the head, drawings, firmware ----------
    async def _device_control(self, a: str, req: dict, aid: str, owner: bool) -> dict:
        dev = await asyncio.to_thread(accounts.device, req.get("device") or "")
        if not dev or dev["account_id"] != aid:
            return {"error": "no such device"}
        s = self.sessions.get(dev["id"])
        if s is None:
            return {"error": f"{dev['name']} is offline"}
        caps = s.hello.get("caps") or []
        if a == "device.ring_off":     # the app's Stop button: end it here and on the Lite
            s.stop_ringing()
            return {"ok": True}
        if a == "device.hush":         # the app's Hush button: shut him up right now
            return {"ok": True, "stopped": s.hush()}
        if a == "device.expr":
            name = str(req.get("name") or "")
            hold = max(0.5, min(30.0, float(req.get("hold") or 3.0)))
            s.send({"type": "expr", "name": name, "hold": hold})
            return {"ok": True}
        if a == "device.state":       # preview a state (listening / thinking / sleep / idle)
            st = str(req.get("state") or "idle")
            if st not in ("idle", "listening", "thinking", "speaking", "sleep"):
                return {"error": "unknown state"}
            if s.mode != "idle":
                return {"error": "he's in a conversation right now"}
            s.send({"type": "state", "state": st})
            return {"ok": True}
        if a == "device.look":
            angle = max(-90.0, min(90.0, float(req.get("angle") or 0)))
            s.send({"type": "look", "angle": angle})
            s.info["look"] = {"angle": angle, "at": time.time()}
            return {"ok": True, "angle": angle}
        if a == "device.cal":         # hearing calibration: which way is straight ahead
            if "cal" not in caps:
                return {"error": "this Lite's firmware is too old for that: update it first"}
            op = str(req.get("op") or "")
            if op not in ("front", "flip", "mirror", "mirror_on", "mirror_off", "reset", ""):
                return {"error": "unknown calibration step"}
            before = (s.info.get("cal") or {}).get("at", 0)
            s.send({"type": "cal", "op": op})
            for _ in range(30):                     # the Lite answers within a few hundred ms
                await asyncio.sleep(0.1)
                got = s.info.get("cal") or {}
                if got.get("at", 0) > before:
                    if got.get("error"):
                        return {"error": got["error"]}
                    return {"ok": True, "front": got.get("front"), "sign": got.get("sign"),
                            "dir": got.get("dir"), "mirror": got.get("mirror")}
            return {"error": "he didn't answer; try again"}
        if a == "device.draw":
            if "draw" not in caps:
                return {"error": "this Lite's firmware can't show drawings yet: flash the new "
                                 "firmware once over USB, then updates can come from here"}
            import base64
            frames = req.get("frames") or []
            if not isinstance(frames, list) or not 1 <= len(frames) <= ART_MAX_FRAMES:
                return {"error": f"send 1 to {ART_MAX_FRAMES} frames"}
            raw = []
            for f in frames:
                try:
                    b = base64.b64decode(f)
                except Exception:                                # noqa: BLE001
                    return {"error": "a frame isn't base64"}
                if len(b) != ART_FRAME_BYTES:
                    return {"error": f"each frame is 16x16 RGB ({ART_FRAME_BYTES} bytes)"}
                raw.append(b)
            fps = max(1, min(30, int(req.get("fps") or 8)))
            hold = max(0, min(255, int(req.get("hold") if req.get("hold") is not None else 15)))
            loop = bool(req.get("loop", len(raw) > 1))
            n = len(raw)
            for i, b in enumerate(raw):
                # kind 3: [3, index, count, fps, hold seconds (0 = until cleared), loop] + RGB
                s._put(bytes([3, i, n, fps, hold, 1 if loop else 0]) + b)
            s.art_until = time.monotonic() + (hold or 3600)
            return {"ok": True, "frames": n}
        if a == "device.draw.clear":
            s.send({"type": "draw", "op": "clear"})
            s.art_until = 0.0
            return {"ok": True}
        if a == "device.ota":
            if not owner:
                return {"error": "only the relay's owner can update firmware"}
            if "ota" not in caps:
                return {"error": "this Lite's firmware can't update itself yet: flash the new "
                                 "firmware once over USB, and every update after that can come "
                                 "from here"}
            fw = self.firmware.get(str(req.get("fw") or ""))
            if not fw or not fw.get("done"):
                return {"error": "upload the firmware file first"}
            if s.mode != "idle":
                return {"error": "he's in a conversation, try again in a moment"}
            token = secrets.token_urlsafe(18)
            self.fw_links[token] = {"fw": fw["id"], "until": time.time() + 900}
            base = _public_base(s)
            s.info["ota"] = {"state": "sent", "pct": 0, "at": time.time(), "version": fw.get("version", "")}
            s.send({"type": "ota", "url": f"{base}/fw/{token}.bin", "size": fw["size"],
                    "md5": fw["md5"], "version": fw.get("version", "")})
            print(f"[relay] {dev['name']}: firmware update sent ({fw['size']} bytes, "
                  f"{fw.get('version') or 'unknown version'})", flush=True)
            return {"ok": True}
        return {"error": f"unknown action {a!r}"}

    def _fw_upload(self, req: dict) -> dict:
        """firmware.bin in pieces (a websocket message tops out at 1 MiB):
        {"upload": id or "", "index", "count", "data": base64}. The last piece checks the image."""
        import base64
        import hashlib
        uid = str(req.get("upload") or "") or secrets.token_hex(8)
        idx, count = int(req.get("index") or 0), int(req.get("count") or 1)
        if not 1 <= count <= 64 or not 0 <= idx < count:
            return {"error": "bad piece numbers"}
        try:
            chunk = base64.b64decode(req.get("data") or "")
        except Exception:                                        # noqa: BLE001
            return {"error": "that piece isn't base64"}
        fw = self.firmware.setdefault(uid, {"id": uid, "parts": {}, "count": count, "done": False,
                                            "at": time.time()})
        fw["parts"][idx] = chunk
        # forget old uploads (they live in memory)
        for k in [k for k, v in self.firmware.items() if time.time() - v["at"] > 3600 and k != uid]:
            del self.firmware[k]
        if len(fw["parts"]) < count:
            return {"ok": True, "upload": uid, "have": len(fw["parts"])}
        data = b"".join(fw["parts"][i] for i in range(count))
        fw.pop("parts")
        if len(data) < 64 * 1024 or len(data) > 3 * 1024 * 1024 or data[0] != 0xE9:
            del self.firmware[uid]
            return {"error": "that doesn't look like an ESP32 firmware image. Use "
                             ".pio/build/reedus_lite_s3/firmware.bin"}
        fw.update(data=data, size=len(data), md5=hashlib.md5(data).hexdigest(), done=True,
                  version=_fw_version(data))
        return {"ok": True, "upload": uid, "fw": uid, "size": len(data), "version": fw["version"]}

    def _fw_latest(self) -> dict:
        """The newest CI build (.github/workflows/lite-firmware.yml publishes it as a GitHub
        release), fetched into the same place an upload goes."""
        import hashlib
        import requests
        url = config.env("RELAY_FW_URL", "https://github.com/Danial-Sy/ReedusAIAssistant/releases/"
                                         "download/lite-fw-latest/firmware.bin")
        try:
            r = requests.get(url, timeout=30)
        except Exception as e:                                   # noqa: BLE001
            return {"error": f"couldn't reach the latest build ({type(e).__name__})"}
        if r.status_code != 200:
            return {"error": f"no published build yet (HTTP {r.status_code}). It appears after the "
                             f"GitHub action 'Lite firmware' runs, or upload a firmware.bin"}
        data = r.content
        if len(data) < 64 * 1024 or data[0] != 0xE9:
            return {"error": "the published file isn't an ESP32 firmware image"}
        uid = "latest-" + hashlib.md5(data).hexdigest()[:10]
        self.firmware[uid] = {"id": uid, "data": data, "size": len(data), "done": True,
                              "md5": hashlib.md5(data).hexdigest(), "version": _fw_version(data),
                              "at": time.time()}
        return {"ok": True, "fw": uid, "size": len(data), "version": self.firmware[uid]["version"]}

    def _fw_check(self) -> dict:
        """Which commit the latest build was made from, without downloading it: the GitHub
        release's details. CI stamps that commit into the version (0.3.0-s3.<sha>), so the app
        can tell whether a Lite is already running it. {"sha": "6c5a42c", "published": iso}
        or {"unknown": True} when the build doesn't come from a GitHub release."""
        import re
        import requests
        cached = getattr(self, "_fw_check_cache", None)
        if cached and time.time() - cached[0] < 60:
            return cached[1]
        url = config.env("RELAY_FW_URL", "https://github.com/Danial-Sy/ReedusAIAssistant/releases/"
                                         "download/lite-fw-latest/firmware.bin")
        m = re.match(r"https://github\.com/([^/]+)/([^/]+)/releases/download/([^/]+)/", url)
        if not m:
            return {"unknown": True}
        try:
            r = requests.get(f"https://api.github.com/repos/{m[1]}/{m[2]}/releases/tags/{m[3]}",
                             headers={"Accept": "application/vnd.github+json"}, timeout=10)
            j = r.json() if r.status_code == 200 else {}
        except Exception as e:                                   # noqa: BLE001
            return {"error": f"couldn't check for updates ({type(e).__name__})"}
        sha = str(j.get("target_commitish") or "")
        if not re.fullmatch(r"[0-9a-f]{7,40}", sha):
            return {"unknown": True}
        out = {"sha": sha[:7], "published": j.get("published_at") or ""}
        self._fw_check_cache = (time.time(), out)
        return out

    @staticmethod
    def _voice_ids() -> list:
        """The Inworld voice ids this relay can use (cached an hour by speech)."""
        try:
            return [v["id"] for v in speech.list_voices().get("voices") or []]
        except Exception:                                        # noqa: BLE001
            return []

    def _preset(self, aid: str):
        from reedus_relay import personality
        return personality.preset(accounts.account(aid), self._voice_ids())

    def _status(self, acc: dict) -> dict:
        from reedus_companion.cloud import providers
        from reedus_relay import models_info
        from reedus_relay import personality
        from reedus_relay.brain import THINK_CHOICES, llm_choice, think_level, usable
        aid = acc["id"]
        pid, model = llm_choice(acc)
        devs = []
        for d in accounts.devices(aid):
            live = self.sessions.get(d["id"])
            devs.append({"id": d["id"], "name": d["name"], "online": live is not None,
                         "napping": live is None and bool((d["settings"] or {}).get("nap")),
                         "state": live.state if live else None, "settings": d["settings"],
                         "last_seen": d["last_seen"],
                         "battery": (live.info.get("battery") if live else None),
                         "status": (live.info.get("status") if live else None),
                         "fw": (live.hello.get("fw") if live else None),
                         "caps": (live.hello.get("caps") if live else None),
                         "ota": (live.info.get("ota") if live else None),
                         "doa": (live.info.get("doa") if live else None),
                         "glance": (live.info.get("glance") if live else None),
                         "wake_near": (live.info.get("wake_near") if live else None),
                         "ringing": bool(live and live.is_ringing())})
        _, rev = memory.bulletin(aid)
        bal = accounts.balance(aid)
        from reedus_relay import funding, vault
        return {"account": _public_account(acc), "balance": round(bal, 4), "billing": funding.billing_status(acc),
                "low": bal < config.LOW_BALANCE_USD, "devices": devs,
                "llm": {"provider": pid, "model": model, "label": providers.label(pid, model),
                        "ready": usable(pid), "info": models_info.info(pid, model)},
                "think": think_level(acc), "think_choices": THINK_CHOICES,
                "personality": personality.setting(acc), "personalities": personality.public(),
                "personality_voice": personality.voice_on(acc),
                "personality_preset": personality.preset(acc, self._voice_ids()),
                "listen": listening.public(acc),
                "providers": [{**p, "models": models_info.annotate(p["id"], p.get("models") or [])}
                              for p in providers.public() if usable(p["id"])],
                "payments": funding.enabled(), "stripe_mode": vault.stripe_mode(),
                "amounts": funding.AMOUNTS, "pairing": len(self.pairing),
                "bulletin_rev": rev, "stt": speech.stt_provider(),
                "voice": (acc.get("settings") or {}).get("voice") or {},
                "glance": (acc.get("settings") or {}).get("glance") or {}}

    def _chat(self, acc: dict, text: str) -> dict:
        """Type to Reedus from the website: same brain and memory, no voice."""
        from reedus_relay.brain import Brain
        if not text.strip():
            return {"error": "empty text"}
        if not accounts.funded(acc["id"]):
            return {"error": "the pool is empty, top up first"}
        from reedus_relay import personality
        target = personality.switch_request(text)
        if target is not None:               # "switch to mean mode", typed
            accounts.set_account_settings(acc["id"], {"personality": target})
            self.refresh_account(acc["id"])
            for sess in self.account_sessions(acc["id"]):
                if hasattr(sess.brain, "set_mode"):
                    sess.brain.set_mode(target)
            from reedus_relay.brain import face_tag, speakable
            return {"text": speakable(face_tag(personality.intro(target))[1]), "usd": 0, "ms": 0,
                    "personality": target}
        if personality.list_request(text):
            from reedus_relay.brain import face_tag, speakable
            return {"text": speakable(face_tag(personality.spoken_list())[1]), "usd": 0, "ms": 0}
        m = meter.Meter()
        brain = Brain(acc, {"id": "app", "name": "the website"})
        convo = f"app-{acc['id']}-{int(time.time() // 1800)}"   # half-hour chat windows
        t0 = time.perf_counter()
        from reedus_relay import voices
        who = voices.typed_who(acc["id"])
        with meter.metering(m):
            reply = brain.reply(text, convo, lambda s: None, who=who if who.active else None)
        accounts.charge(acc["id"], m.usd, f"Chat: {m.summary()}")
        memory.record_turn(acc["id"], "app", convo, text, reply, m.usd, who.turn_id)
        return {"text": reply, "usd": round(m.usd, 5), "ms": int((time.perf_counter() - t0) * 1000)}

    # ---------- Setup: the checklist, keys, tests ----------
    def wake_status(self) -> tuple:
        if not hasattr(self, "_wake"):
            try:
                self._wake = speech.wake_status()
            except Exception as e:                               # noqa: BLE001
                self._wake = (False, f"NONE: {e}")
        return self._wake

    def _setup(self, a: str, req: dict, acc: Optional[dict], owner: bool) -> dict:
        from reedus_relay import funding, vault
        if a == "setup.status":
            return self._setup_status(acc, owner)
        if not owner:
            return {"error": "only the relay's owner can change its keys"}
        name = str(req.get("name") or "")
        if not vault.known(name):
            return {"error": f"unknown key {name!r}"}
        if a == "setup.key":
            value = str(req.get("value") or "").strip()
            if not value:
                return {"error": "paste the key first"}
            res = vault.test(name, value)
            if not res["ok"] and not req.get("force"):
                return {"ok": False, "saved": False, "test": res}
            vault.set_key(name, value)
            return {"ok": True, "saved": True, "test": res, **vault.describe(name)}
        if a == "setup.test":
            return {"ok": True, "test": vault.test(name)}
        if a == "setup.forget":
            vault.set_key(name, "")
            return {"ok": True, **vault.describe(name)}
        return {"error": f"unknown setup action {a!r}"}

    def _setup_status(self, acc: Optional[dict], owner: bool) -> dict:
        """What this relay still needs, in plain words. The owner sees every step; anyone else
        sees pairing their Lite and their credit, plus whether the relay itself is ready."""
        from reedus_companion.cloud import llm_settings, providers
        from reedus_relay import funding, vault
        from reedus_relay.brain import llm_choice, usable
        brains = []
        for p in providers.public():
            if p["id"] == "custom":
                continue
            brains.append({**p, "key": vault.describe(p["env"]) if owner else {"set": usable(p["id"])}})
        have_brain = any(usable(b["id"]) for b in brains)
        stt = speech.stt_provider()
        hearing = speech.stt_ready()
        voice = bool(os.environ.get("INWORLD_API_KEY"))
        devs = accounts.devices(acc["id"]) if acc else []
        online = sum(1 for d in devs if d["id"] in self.sessions)
        bal = accounts.balance(acc["id"]) if acc else 0.0
        pid, model = llm_choice(acc)
        relay_items = [
            {"id": "brain", "title": "AI key", "done": have_brain,
             "detail": f"thinking with {providers.label(pid, model)}" if have_brain
             else "Gemini, Claude, GPT… any one works"},
            {"id": "hearing", "title": "Hearing", "done": hearing,
             "detail": f"{providers.get(stt)['short']} turns speech into text" if hearing
             else "needs a Gemini or OpenAI key (Claude and the rest can't hear)"},
            {"id": "voice", "title": "Voice", "done": voice,
             "detail": "Inworld" if voice else "an Inworld key, so Lite can talk"},
        ]
        mine = [
            {"id": "lite", "title": "Pair your Lite", "done": bool(devs),
             "detail": (f"{len(devs)} paired, {online} online" if devs
                        else "type the code on Lite's face")},
            {"id": "money", "title": "Add credit", "done": bal > 0,
             "detail": f"${bal:.2f} left" if bal > 0 else "every reply costs about a cent"},
        ]
        relay_ready = all(i["done"] for i in relay_items)
        items = (relay_items if owner else []) + mine
        if owner:
            items.append({"id": "payments", "title": "Card payments", "done": funding.enabled(),
                          "optional": True,
                          "detail": f"Stripe, {vault.stripe_mode()} mode" if funding.enabled()
                          else "a Stripe key, so people can top up with a card"})
        out = {"owner": owner, "items": items, "relay_ready": relay_ready,
               "ready": all(i["done"] for i in items if not i.get("optional")) and relay_ready,
               "payments": funding.enabled(), "stripe_mode": vault.stripe_mode(),
               "amounts": funding.AMOUNTS, "public_url": funding.public_base()}
        if owner:
            out["brains"] = brains
            out["services"] = [{**svc, "env": name, "key": vault.describe(name)}
                               for name, svc in vault.SERVICES.items()]
        return out

    def _admin(self, a: str, req: dict) -> dict:
        if a == "account.create":
            out = accounts.create_account(req.get("name") or "Reedus", float(req.get("balance") or 0))
            return {"account": _public_account(out["account"]), "token": out["token"]}
        if a == "device.create":
            out = accounts.create_device(req.get("account") or "", req.get("name") or "Reedus Lite")
            return {"device": out["device"], "token": out["token"]}
        if a == "topup":
            bal = accounts.top_up(req.get("account") or "", float(req.get("usd") or 0),
                                  req.get("what") or "top-up")
            return {"ok": True, "balance": bal}
        if a == "accounts":
            from reedus_relay.db import db
            return {"accounts": db().all("SELECT id, name, balance_usd, spent_usd FROM accounts")}
        return {"error": f"unknown admin action {a!r}"}


def _voice_prefs(req: dict) -> dict:
    """{"id", "speed"?, "style"?} from an app request, cleaned up."""
    out = {"id": str(req.get("voice") or req.get("id") or "").strip()[:60]}
    try:
        sp = float(req.get("speed") or 0)
        if 0.5 <= sp <= 1.5 and abs(sp - 1.0) > 0.01:
            out["speed"] = round(sp, 2)
    except (TypeError, ValueError):
        pass
    style = str(req.get("style") or "").strip()[:300]
    if style:
        out["style"] = style
    model = str(req.get("model") or "").strip()
    if model and model in {m["id"] for m in speech.VOICE_MODELS}:
        out["model"] = model
    return out


def _default_voice() -> str:
    try:
        from reedus_companion.voice import voice_prefs
        return voice_prefs.inworld_voice()
    except Exception:                                            # noqa: BLE001
        return "Theodore"


def _public_base(session=None) -> str:
    """https://<this relay>, for links a Lite downloads from."""
    from reedus_relay import funding
    base = (funding.public_base() or "").rstrip("/")
    if base:
        return base
    dom = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "")
    return f"https://{dom}" if dom else f"http://127.0.0.1:{config.PORT}"


def _fw_version(data: bytes) -> str:
    """Our FW_VERSION string (config.h, e.g. 0.3.0-s3) as it sits in the image, else the
    version in the ESP-IDF app header."""
    import re
    m = re.search(rb"\b(\d+\.\d+\.\d+-s3[\w.-]*)\x00", data)
    if m:
        return m.group(1).decode("ascii", "replace")
    try:
        if data[0x20:0x24] == bytes.fromhex("3254cdab"):
            return data[0x30:0x50].split(b"\x00")[0].decode("ascii", "replace")
    except Exception:                                            # noqa: BLE001
        pass
    return ""


def _secrets_h(token: str, host: str) -> str:
    """firmware/src/secrets.h for a new Lite, ready to paste (Wi-Fi left for you)."""
    from reedus_relay import funding
    h = (host or funding.public_base()).replace("https://", "").replace("http://", "").strip("/") \
        or "your-relay.up.railway.app"
    local = h.split(":")[0] in ("localhost", "127.0.0.1") or h.startswith(("192.168.", "10."))
    port = int(h.split(":")[1]) if ":" in h else (8080 if local else 443)
    return (
        "// ReedusLiteS3/firmware/src/secrets.h\n"
        "#pragma once\n\n"
        "#define WIFI_SSID \"your-network-name\"   // 2.4 GHz\n"
        "#define WIFI_PASS \"your-password\"\n\n"
        f"#define RELAY_HOST \"{h.split(':')[0]}\"\n"
        f"#define RELAY_PORT {port}\n"
        f"#define RELAY_TLS {0 if local else 1}\n\n"
        f"#define LITE_TOKEN \"{token}\"\n")


def _public_account(acc: Optional[dict]) -> Optional[dict]:
    if not acc:
        return None
    return {"id": acc["id"], "name": acc["name"], "balance": round(float(acc["balance_usd"]), 4),
            "spent": round(float(acc["spent_usd"]), 4), "owner": accounts.is_owner(acc)}


_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
          ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
          ".json": "application/json", ".webmanifest": "application/manifest+json",
          ".ico": "image/x-icon", ".woff2": "font/woff2"}


def _response(body: bytes, ctype: str, cors: bool = False):
    from websockets.datastructures import Headers
    from websockets.http11 import Response
    h = [("Content-Type", ctype), ("Content-Length", str(len(body))), ("Cache-Control", "no-cache"),
         ("X-Content-Type-Options", "nosniff")]
    if cors:        # the website can live elsewhere (reedos.vercel.app) and still ask
        h.append(("Access-Control-Allow-Origin", "*"))
    return Response(200, "OK", Headers(h), body)


def _file_response(path: str):
    """A file of the website (config.UI_DIR), or None. No listings, no escaping the dir."""
    root = config.UI_DIR
    if not root.is_dir():
        return None
    rel = path.lstrip("/") or "index.html"
    try:
        target = (root / rel).resolve()
        target.relative_to(root.resolve())
    except (ValueError, OSError):
        return None
    if target.is_dir():
        target = target / "index.html"
    if not target.is_file():
        return None
    return _response(target.read_bytes(), _TYPES.get(target.suffix.lower(), "application/octet-stream"))


async def serve(hub: Hub, host: str = config.HOST, port: int = config.PORT):
    from websockets.asyncio.server import serve as ws_serve

    def process_request(connection, request):
        path = request.path.split("?")[0]
        upgrade = request.headers.get("Upgrade", "").lower() == "websocket"
        if path.rstrip("/") in ("/lite", "/app") and upgrade:
            return None
        if path.rstrip("/") == "/health":
            return connection.respond(HTTPStatus.OK, "reedus relay ok\n")
        if path.startswith("/fw/") and path.endswith(".bin"):
            tok = path[4:-4]
            link = hub.fw_links.get(tok)
            fw = hub.firmware.get(link["fw"]) if link else None
            if not link or time.time() > link["until"] or not fw or not fw.get("data"):
                return connection.respond(HTTPStatus.NOT_FOUND, "no such firmware\n")
            return _response(fw["data"], "application/octet-stream")
        if path == "/relay.json":
            # the website asks: is this relay set up yet, and does setup need a code?
            return _response(json.dumps({"relay": True, "name": config.RELAY_NAME, "app": "/app",
                                         "claimed": accounts.claimed(),
                                         "setup_code": bool(config.ADMIN_TOKEN)}).encode(),
                             "application/json", cors=True)
        if not upgrade:
            got = _file_response(path)
            if got is not None:
                return got
            if path in ("/", ""):
                return connection.respond(HTTPStatus.OK, "reedus relay ok\n")
        return connection.respond(HTTPStatus.NOT_FOUND, "not here\n")

    async def handler(ws):
        path = ws.request.path.split("?")[0].rstrip("/")
        if path == "/lite":
            await hub.device(ws)
        elif path == "/app":
            await hub.app(ws)

    return await ws_serve(handler, host, port, process_request=process_request,
                          max_size=2 ** 20, ping_interval=20, ping_timeout=20)

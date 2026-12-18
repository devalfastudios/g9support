"""Сховище даних: локальний JSON-файл (для запуску на ПК) або Firebase Realtime Database
(для безкоштовного хостингу, де диск тимчасовий)."""
import asyncio
import json
import logging
import os
from pathlib import Path

import aiohttp

ROOT = "g9_support"


class JsonStore:
    def __init__(self, path: Path):
        self.path = path

    async def load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    async def save(self, data: dict, keys) -> None:
        try:
            self.path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except OSError:
            logging.exception("Не вдалося зберегти %s", self.path)


class FirebaseStore:
    SCOPES = [
        "https://www.googleapis.com/auth/firebase.database",
        "https://www.googleapis.com/auth/userinfo.email",
    ]

    def __init__(self, db_url: str, credentials_json: str):
        from google.oauth2 import service_account

        self.url = db_url.rstrip("/")
        self.creds = service_account.Credentials.from_service_account_info(
            json.loads(credentials_json), scopes=self.SCOPES
        )

    def _token(self) -> str:
        from google.auth.transport.requests import Request

        if not self.creds.valid:
            self.creds.refresh(Request())
        return self.creds.token

    async def _request(self, method: str, key: str, body=None):
        token = await asyncio.to_thread(self._token)
        path = f"{self.url}/{ROOT}/{key}.json" if key else f"{self.url}/{ROOT}.json"
        async with aiohttp.ClientSession() as session:
            async with session.request(
                method, path, params={"access_token": token},
                data=json.dumps(body, ensure_ascii=False).encode() if body is not None else None,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"Firebase {method} {key}: {resp.status} {await resp.text()}")
                return await resp.json()

    async def load(self) -> dict:
        return await self._request("GET", "") or {}

    async def save(self, data: dict, keys) -> None:
        for key in keys:
            try:
                await self._request("PUT", key, data.get(key))
            except Exception:
                logging.exception("Не вдалося зберегти ключ %s у Firebase", key)


def make_store(base_dir: Path):
    url = os.getenv("FIREBASE_DB_URL", "").strip()
    cred = os.getenv("FIREBASE_CREDENTIALS", "").strip()
    if url and cred:
        logging.info("Сховище: Firebase")
        return FirebaseStore(url, cred)
    logging.info("Сховище: локальний файл data.json")
    return JsonStore(base_dir / "data.json")

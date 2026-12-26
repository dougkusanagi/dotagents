# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright>=1.50"]
# ///
"""Gera imagens e vídeos no site muse.ai sem mostrar janela.

Usa o Chrome instalado com um perfil exclusivo, separado do Chrome do dia a dia.

  uv run muse.py login                      abre a janela para o usuário entrar (uma vez)
  uv run muse.py status                     confere a sessão
  uv run muse.py generate "pedido"          gera e salva em Downloads
  uv run muse.py generate "ajuste" --thread URL   continua uma conversa
  uv run muse.py save URL                   salva a última mídia de uma conversa, sem gerar

A saída é um JSON em stdout. Códigos: 0 ok, 1 falha, 2 uso, 3 sem login,
4 tempo esgotado, 5 perfil em uso, 6 o Muse respondeu sem mídia.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

NEW_THREAD = "https://muse.ai/thread/new"
THREAD_RE = re.compile(r"^https://muse\.ai/thread/[0-9a-f-]{36}$")
MEDIA_RE = re.compile(r"^Abrir (imagem|vídeo)", re.I)
DATA = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local/share") / "muse-skill"
PROFILE = DATA / "profile"
ERROR_SHOT = DATA / "ultimo-erro.png"


class MuseError(Exception):
    def __init__(self, code, message, **extra):
        super().__init__(message)
        self.code, self.extra = code, extra


def emit(ok, **data):
    print(json.dumps({"ok": ok, **data}, ensure_ascii=False, indent=2))


class Lock:
    """Impede dois usos simultâneos do perfil; o sistema libera a trava se o processo cair."""

    def __enter__(self):
        DATA.mkdir(parents=True, exist_ok=True)
        self.file = open(DATA / "lock", "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise MuseError(5, "Outro pedido do Muse está em andamento. Espere ele terminar.")
        return self

    def __exit__(self, *_):
        self.file.close()


def chrome_path():
    bases = [os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
    for base in filter(None, bases):
        exe = Path(base) / "Google/Chrome/Application/chrome.exe"
        if exe.exists():
            return exe
    mac = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    exe = shutil.which("google-chrome") or shutil.which("google-chrome-stable") or (mac if mac.exists() else None)
    if exe:
        return exe
    raise MuseError(1, "Google Chrome não encontrado.")


def open_context(p):
    return p.chromium.launch_persistent_context(
        str(PROFILE),
        channel="chrome",
        headless=True,
        locale="pt-BR",
        viewport={"width": 1280, "height": 900},
        accept_downloads=True,
    )


def composer(page):
    return page.get_by_role("textbox", name="Mensagem", exact=True)


def open_thread(page, url):
    page.goto(url, wait_until="domcontentloaded", timeout=45_000)
    signed_out = page.get_by_text("Entre ou crie uma conta")
    try:
        composer(page).or_(signed_out).first.wait_for(state="visible", timeout=30_000)
    except PlaywrightTimeout:
        raise MuseError(1, "A página do Muse não abriu como esperado. Veja a captura.")
    if signed_out.is_visible():
        raise MuseError(3, "Sem login no Muse. Rode o comando login.")


def with_page(action):
    if not PROFILE.exists():
        raise MuseError(3, "Ainda não há login. Rode o comando login.")
    with Lock(), sync_playwright() as p:
        ctx = open_context(p)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                return action(page)
            except (MuseError, PlaywrightError) as exc:
                shot = None
                try:
                    page.screenshot(path=str(ERROR_SHOT))
                    shot = str(ERROR_SHOT)
                except PlaywrightError:
                    pass
                if isinstance(exc, MuseError):
                    exc.extra.setdefault("captura", shot)
                    raise
                raise MuseError(1, str(exc).splitlines()[0], captura=shot, conversa=page.url)
        finally:
            ctx.close()


def cmd_login(_args):
    PROFILE.mkdir(parents=True, exist_ok=True)
    with Lock():
        # Chrome comum, sem automação: só o usuário digita nesta janela.
        subprocess.run(
            [str(chrome_path()), f"--user-data-dir={PROFILE}", "--no-first-run",
             "--no-default-browser-check", "--disable-background-mode", "--new-window",
             "https://muse.ai/"],
            check=False,
        )
    return cmd_status(_args)


def cmd_status(_args):
    with_page(lambda page: open_thread(page, NEW_THREAD))
    return {"mensagem": "Sessão do Muse ativa."}


def unique_path(folder, stem, suffix):
    path, n = folder / f"{stem}{suffix}", 2
    while path.exists():
        path, n = folder / f"{stem}-{n}{suffix}", n + 1
    return path


def save_media(page, index, folder, stem):
    page.get_by_role("button", name=MEDIA_RE).nth(index).click()
    share = page.get_by_role("button", name="Compartilhar", exact=True)
    dialog = page.get_by_role("dialog").filter(has=share).last
    dialog.wait_for(state="visible", timeout=15_000)
    dialog.get_by_role("button", name="Mais opções").first.click()
    with page.expect_download(timeout=90_000) as info:
        page.get_by_role("menuitem", name="Salvar", exact=True).click()
    download = info.value
    path = unique_path(folder, stem, Path(download.suggested_filename).suffix)
    download.save_as(str(path))
    if not path.stat().st_size:
        raise MuseError(1, "O arquivo baixado veio vazio.", conversa=page.url)
    dialog.get_by_role("button", name="Fechar", exact=True).first.click()
    dialog.wait_for(state="hidden", timeout=10_000)
    return str(path)


def target(args):
    folder = Path(args.out).expanduser().resolve()
    folder.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", args.name.lower()).strip("-") or "muse"
    return folder, f"{slug}-{datetime.now():%Y%m%d-%H%M%S}"


def check_thread(url):
    if not THREAD_RE.match(url):
        raise MuseError(2, "Endereço de conversa inválido.")


def cmd_save(args):
    check_thread(args.thread)
    folder, stem = target(args)

    def action(page):
        open_thread(page, args.thread)
        media = page.get_by_role("button", name=MEDIA_RE)
        try:
            media.first.wait_for(state="visible", timeout=20_000)
        except PlaywrightTimeout:
            raise MuseError(6, "Esta conversa ainda não tem mídia.", conversa=page.url)
        page.wait_for_timeout(3_000)
        return {"arquivos": [save_media(page, media.count() - 1, folder, stem)],
                "conversa": page.url}

    return with_page(action)


def cmd_generate(args):
    prompt = " ".join(args.prompt.split())
    if not prompt:
        raise MuseError(2, "O pedido está vazio.")
    if args.thread:
        check_thread(args.thread)
    folder, stem = target(args)

    def action(page):
        open_thread(page, args.thread or NEW_THREAD)
        media = page.get_by_role("button", name=MEDIA_RE)
        if args.thread:
            page.wait_for_timeout(5_000)  # o histórico carrega depois do campo
        before = media.count()

        box = composer(page)
        box.click()
        page.keyboard.insert_text(prompt)
        page.keyboard.press("Enter")
        try:
            page.wait_for_url(THREAD_RE, timeout=30_000)
        except PlaywrightTimeout:
            raise MuseError(1, "O pedido não foi enviado.")

        def text():
            return page.get_by_role("log").last.inner_text()

        # Termina quando há mídia nova e a página fica parada por 6 s.
        # Sem mídia, 60 s sem mudança indicam recusa ou pergunta do Muse.
        start = changed = time.monotonic()
        last = None
        while True:
            page.wait_for_timeout(1_000)
            now, state = time.monotonic(), (media.count(), text())
            if state != last:
                last, changed = state, now
            if state[0] > before and now - changed >= 6:
                break
            if state[0] <= before and now - changed >= 60 and now - start >= 90:
                raise MuseError(6, "O Muse não entregou mídia.", conversa=page.url,
                                resposta=state[1][-800:])
            if now - start > args.timeout:
                raise MuseError(4, "Tempo esgotado. A geração pode continuar no site; não reenvie.",
                                conversa=page.url)
        files = [save_media(page, i, folder, stem) for i in range(before, media.count())]
        return {"arquivos": files, "conversa": page.url, "pedido": prompt,
                "segundos": round(time.monotonic() - start)}

    return with_page(action)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Gera mídia no muse.ai sem mostrar janela.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login").set_defaults(run=cmd_login)
    sub.add_parser("status").set_defaults(run=cmd_status)
    gen = sub.add_parser("generate")
    gen.add_argument("prompt")
    gen.add_argument("--thread", help="conversa a continuar")
    gen.add_argument("--timeout", type=int, default=300, help="segundos")
    gen.set_defaults(run=cmd_generate)
    save = sub.add_parser("save")
    save.add_argument("thread")
    save.set_defaults(run=cmd_save)
    for command in (gen, save):
        command.add_argument("--out", default=str(Path.home() / "Downloads"))
        command.add_argument("--name", default="muse", help="começo do nome do arquivo")
    args = parser.parse_args()
    try:
        emit(True, **args.run(args))
    except MuseError as exc:
        emit(False, codigo=exc.code, erro=str(exc), **exc.extra)
        sys.exit(exc.code)


if __name__ == "__main__":
    main()

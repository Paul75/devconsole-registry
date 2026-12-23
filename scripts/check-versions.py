#!/usr/bin/env python3
"""Detecte les nouvelles versions upstream et met a jour versions.json.

Usage:
  scripts/check-versions.py                  # rapport ; questionnaire interactif
                                             #   si terminal (outils, write, sha, commit)
  scripts/check-versions.py --write          # ecrit versions.json (+ sync embarquée DevConsole)
  scripts/check-versions.py --tool node,bun  # sous-ensemble
  scripts/check-versions.py --write --sha    # + telecharge pour calculer sha256
  scripts/check-versions.py --write --commit # + committe registry et embarquee (message genere)
  scripts/check-versions.py --write --fill-sha  # calcule les sha256 manquants des entrees existantes
  scripts/check-versions.py --add php@8.5.10 # ajoute une version (entry JSON stdin)
  scripts/check-versions.py --quiet          # seules les updates et le resume
  scripts/check-versions.py --elapsed        # duree totale (par outil avec --verbose)
  scripts/check-versions.py --verbose        # affichage detaille : une ligne par outil
  scripts/check-versions.py --no-color       # sortie monochrome forcee

Outils GitHub releases: node, bun, caddy, mailpit, composer, zed, vscodium,
tabby, uniterm, oxideterm, go, postgres, windterm, bruno, cloudflared, gh, jq, keepassxc, lazygit,
mkcert, uv, drawio, gimp.
Outils APIs dediees: python (python-build-standalone + SHA256SUMS), vscode
(update.code.visualstudio.com), jdk (Adoptium API), rust (channel-rust-stable.toml),
mariadb (downloads.mariadb.org REST), mysql (tags GitHub mysql/mysql-server),
maven (apache/maven tags),
android_studio (page stable developer.android.com/studio),
android_sdk (repository2-3.xml de Google),
redis (redis/redis GitHub releases), mongodb (mongodb/mongo tags),
sqlite (page download.html de sqlite.org — commentaire CSV embarqué ;
sha256 calculés par téléchargement avec --sha, sqlite.org ne publiant que
des SHA3-256).
Outils detect-only (build local/CI requis): php, git — reportent la nouvelle
version sans deriver les URLs; lancer scripts/update-builds.sh pour construire
et publier, puis integrer la release dans versions.json.

Non couverts (pas d'API publique stable): wezterm.
sublime_merge: pas d'API non plus, mais le schema de nommage
(sublime_merge_build_NNNN) permet une detection par sondage HEAD (croissance
exponentielle + dichotomie) — les archives publiees restent disponibles.

Affichage: rapport sobre et colore sur stderr (stdout reste reserve a
--json). Pendant les controles, une seule ligne dynamique est reecrite en
place : toupie + outil en cours + progression en pourcentage (et compteur de
trouvailles, duree avec --elapsed). Les trouvailles (mises a jour, erreurs)
s'affichent au fil de l'eau, suivies du resume final ; les outils a jour ne
sont plus listes individuellement. --verbose retablit l'affichage detaille
ancien (une ligne par outil, durees par outil avec --elapsed). Couleurs
automatiques: desactivees sans TTY (pipe/CI), si NO_COLOR=1 ou TERM=dumb, ou
avec --no-color ; FORCE_COLOR les retablit meme redirigees.

Sans argument sur un terminal interactif (POSIX), une page de cases a cocher
(« Options du run ») demande d'abord les choix — ecriture des mises a jour
(--write), calcul des sha256 des nouveautes par telechargement (--sha, lent),
completement des sha256 manquants des entrees existantes (--fill-sha, lent ;
remplace la verification des nouveautes et n'a pas de selecteur), commit
(--commit), duree (--elapsed) — l'ecriture est pre-cochee (un espace la
 decoche pour rester en simple rapport) — puis les outils a traiter (vide =
tous) et le tools_dir DevConsole (vide = detection auto), et affiche le plan
suivi. Si
l'ecriture a ete cochee, un selecteur permet de decocher ce qu'on ne veut pas
(espace coche/decoche, fleches naviguent, entree applique, q quitte sans rien
ecrire) — sa validation vaut confirmation finale, puis l'ecriture et le
commit sont effectues. Avec des arguments ou sans TTY (pipe/CI) : aucun
questionnaire, comportement classique (en mode rapport avec --tool..., le
selecteur et les questions o/n restent proposes sur terminal).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
VERSIONS_PATH = ROOT / "versions.json"
USER_AGENT = "devconsole-registry-check-versions/1.0"


# ─── affichage console ──────────────────────────────────────────────────────
#
# Sortie sobre type npm/pnpm sur stderr (stdout reste reserve a --json) :
# ✓ vert = succes, ↑ cyan = update, ⚠ jaune = avertissement, ✗ rouge =
# erreur, texte secondaire en dim. Toute la mise en forme passe par la
# facade `ui` : aucun print() colore ne doit rester dans les checkers.

ANSI_RE = re.compile(r"\033\[[0-9;]*m")


class _UI:
    """Facades d'affichage partagees par tout le script.

    Couleurs auto-desactivees sans TTY (pipe/CI), si NO_COLOR=1 ou TERM=dumb,
    ou avec --no-color ; FORCE_COLOR (≠ "0") les retablit meme redirigees.
    L'ordre de priorite : --no-color / NO_COLOR > FORCE_COLOR > TERM=dumb >
    TTY detecte. Toute sortie stderr passe par _emit(), qui se coordonne avec
    la ligne de progression dynamique (prog) pour ne pas s'entrelacer avec
    son thread toupie.
    """

    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    CYAN = "\033[36m"

    OK = "✓"
    UP = "↑"
    SAME = "="
    WARN = "⚠"
    ERR = "✗"

    def __init__(self) -> None:
        self.enabled = False
        self.quiet = False

    def init(self, *, no_color: bool = False, quiet: bool = False) -> None:
        """Resout couleurs (TTY/NO_COLOR/FORCE_COLOR/--no-color) et quiet."""
        self.quiet = quiet
        if no_color or os.environ.get("NO_COLOR"):
            self.enabled = False
        elif (force := os.environ.get("FORCE_COLOR")) is not None and force != "0":
            self.enabled = True
        elif os.environ.get("TERM") == "dumb":
            self.enabled = False
        else:
            self.enabled = sys.stderr.isatty()
        if self.enabled and os.name == "nt":
            os.system("")  # active l'interpretation ANSI (Windows 10+)

    # ── sortie coordonnee ──

    def _emit(self, text: str, *, end: str = "\n") -> None:
        """Ecrit sur stderr en verrouillant la ligne de progression si elle
        est active (thread toupie) : la ligne dynamique est effacee d'abord
        (\r\x1b[2K) car le curseur y est laisse en fin de ligne — sans cela
        le texte s'ajouterait apres la toupie au lieu de s'imprimer au-dessus.
        Le tick suivant redessine la ligne dynamique sous le texte emis."""
        if (lock := prog.output_lock()) is not None:
            with lock:
                sys.stderr.write("\r\x1b[2K" + text + end)
        else:
            sys.stderr.write(text + end)

    # ── composition de fragments ──

    def paint(self, text: str, *codes: str) -> str:
        if not self.enabled or not codes:
            return text
        return "".join(codes) + text + self.RESET

    def bold(self, text: str) -> str:
        return self.paint(text, self.BOLD)

    def dim(self, text: str) -> str:
        return self.paint(text, self.DIM)

    def good(self, text: str) -> str:
        return self.paint(text, self.GREEN)

    def bad(self, text: str) -> str:
        return self.paint(text, self.RED)

    def warn_c(self, text: str) -> str:
        return self.paint(text, self.YELLOW)

    def accent(self, text: str) -> str:
        return self.paint(text, self.CYAN)

    def plain_len(self, text: str) -> int:
        return len(ANSI_RE.sub("", text))

    # ── lignes du rapport ──

    def header(self, tools: int, modes: list[str]) -> None:
        """Entete discrete : contexte du run (outils, mode/flags actifs)."""
        if self.quiet:
            return
        self._emit(
            self.dim(
                f"check-versions — {tools} outil{'s' if tools > 1 else ''} — "
                + " · ".join(modes)
            )
        )

    def tool(self, name: str, width: int = 0) -> None:
        self._emit(self.bold(f"→ {name:<{width}}"))

    def uptodate(self, label: str) -> None:
        if self.quiet:
            return
        self._emit(f"  {self.dim(self.SAME)} {self.dim(f'à jour ({label})')}")

    def update(self, upd: Update) -> None:
        old = upd.old_version or "—"
        self._emit(
            f"  {self.accent(self.UP)} {self.dim(old)} {self.dim('→')} "
            f"{self.accent(upd.new_version)} {self.dim(f'[{upd.mode}]')}"
        )

    def finding(self, upd: Update, width: int = 0) -> None:
        """Trouvaille du mode compact : « ↑ outil  ancien → neuf [mode] ».
        Le nom est inclus (pas de ligne d'outil separate)."""
        old = upd.old_version or "—"
        name = f"{upd.tool:<{width}}" if width else upd.tool
        self._emit(
            f"  {self.accent(self.UP)} {self.bold(name)} "
            f"{self.dim(old)} {self.dim('→')} {self.accent(upd.new_version)} "
            f"{self.dim(f'[{upd.mode}]')}"
        )

    def tool_error(self, msg: str) -> None:
        self._emit(
            f"  {self.paint(self.ERR, self.BOLD, self.RED)} {self.bad(msg)}"
        )

    def finding_error(self, name: str, msg: str) -> None:
        """Erreur du mode compact : « ✗ outil — erreur : ... »."""
        self._emit(
            f"  {self.paint(self.ERR, self.BOLD, self.RED)} {self.bold(name)} "
            f"{self.dim('—')} {self.bad(msg)}"
        )

    def elapsed_line(self, seconds: float) -> None:
        self._emit(f"    {self.dim(fmt_duration(seconds))}")

    def progress(self, msg: str) -> None:
        if self.quiet:
            return
        self._emit(f"  {self.dim('…')} {self.dim(msg)}")

    def warn(self, msg: str) -> None:
        self._emit(
            f"  {self.paint(self.WARN, self.YELLOW)} {self.warn_c(msg)}"
        )

    def error(self, msg: str) -> None:
        self._emit(
            f"  {self.paint(self.ERR, self.BOLD, self.RED)} {self.bad(msg)}"
        )

    def ok(self, msg: str) -> None:
        self._emit(f"{self.paint(self.OK, self.GREEN)} {msg}")

    def note(self, msg: str) -> None:
        """Message neutre (toujours affiche, meme en --quiet)."""
        self._emit(f"  {self.dim(msg)}")

    def detail(self, msg: str) -> None:
        """Ligne de detail non coloree (multi-ligne acceptable)."""
        self._emit("\n".join(f"     {line}" for line in msg.splitlines() or [""]))

    def blank(self) -> None:
        self._emit("")

    def summary(self, lines: list[str]) -> None:
        """Bloc final : regle de titre dimensionnee au contenu colorise.
        Un seul write atomique : jamais de coupure par le thread toupie."""
        width = max((self.plain_len(l) for l in lines), default=0)
        body = ["", f"  {self.bold('Résumé')} {self.dim('─' * (width + 2))}"]
        body.extend(f"    {line}" for line in lines)
        self._emit("\n".join(body))


ui = _UI()


def fmt_duration(seconds: float) -> str:
    """Duree a la francaise : « 3,2 s », « 1 min 05 »."""
    if seconds >= 60:
        return f"{int(seconds // 60)} min {int(seconds % 60):02d}"
    return f"{seconds:.1f}".replace(".", ",") + " s"


class _Progress:
    """Ligne de progression dynamique : une seule ligne reecrite en place.

    Pendant la boucle de controles, le terminal n'affiche pas un outil par
    ligne mais une ligne unique « ⠹ node (3/24 · 12 % · ↑2) » : un thread
    secondaire anime le toupie pendant que le thread principal est bloque
    dans le reseau ; les trouvailles s'impriment au-dessus via _emit() et la
    ligne se redessine dessous au tick suivant. Inactive sans TTY, en
    --quiet ou --verbose (affichages classiques). finish() arrete le thread
    et efface la ligne.
    """

    SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self) -> None:
        self.enabled = False
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._frame = 0
        self._total = 0
        self._index = 0
        self._name = ""
        self._n_found = 0
        self._elapsed_flag = False
        self._t0 = 0.0

    def output_lock(self) -> threading.Lock | None:
        """Verrou a prendre pour ecrire sur stderr sans entrelacer."""
        return self._lock if self.enabled else None

    def start(
        self, *, total: int, elapsed: bool = False, enabled: bool = True
    ) -> None:
        if not (enabled and not ui.quiet and total > 0 and interactive_terminal()):
            return
        self._total = total
        self._elapsed_flag = elapsed
        self._t0 = time.perf_counter()
        self._stop.clear()
        self._thread = threading.Thread(target=self._spin, daemon=True)
        self.enabled = True
        self._thread.start()

    def step(self, name: str, index: int, n_found: int) -> None:
        """Annonce l'outil en cours (index 0-based) et redessine la ligne."""
        if not self.enabled:
            return
        with self._lock:
            self._name = name
            self._index = index
            self._n_found = n_found
            self._draw()

    def finish(self) -> None:
        """Arrete le toupie puis efface la ligne."""
        if not self.enabled:
            return
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        with self._lock:
            sys.stderr.write("\r\x1b[2K")
            sys.stderr.flush()
        self.enabled = False

    def _spin(self) -> None:
        while not self._stop.wait(0.12):
            with self._lock:
                self._frame += 1
                self._draw()

    def _draw(self) -> None:
        frame = self.SPINNER[self._frame % len(self.SPINNER)]
        sys.stderr.write("\r\x1b[2K" + self._render(frame))
        sys.stderr.flush()

    def _render(self, frame: str) -> str:
        pct = round(100 * (self._index + 1) / self._total)
        bits = [f"({self._index + 1}/{self._total} · {pct} %)"]
        if self._n_found:
            bits.append(f"{ui.accent(ui.UP)}{self._n_found}")
        if self._elapsed_flag:
            bits.append(fmt_duration(time.perf_counter() - self._t0))
        return f"  {ui.accent(frame)} {ui.bold(self._name)} {ui.dim(' · '.join(bits))}"


prog = _Progress()


# ─── selection interactive (mode rapport sans --write) ──────────────────────


def _read_key() -> str:
    """Une touche en cbreak (POSIX) : 'up'/'down'/'enter'/'esc' ou caractere.

    Ctrl-C est traduit en KeyboardInterrupt (meme comportement que le reste
    du script). termios/tty/select importes ici : le module reste importable
    sur Windows (le selecteur n'y est simplement pas propose)."""
    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        # Lire via os.read() directement (et pas sys.stdin.read / buffer) :
        # les couches tamponnees de Python debordent un chunk entier dans
        # leur tampon interne, ce qui viderait les octets restants de la
        # sequence fleche avant le select() et transformerait chaque fleche
        # en « esc ». os.read consomme exactement un octet du tty.
        raw = os.read(fd, 1)
        if not raw:
            return "esc"
        ch = raw.decode("utf-8", "replace")
        if ch == "\x1b":
            r, _, _ = select.select([fd], [], [], 0.05)
            if not r:
                return "esc"
            if os.read(fd, 1).decode("utf-8", "replace") != "[":
                return "esc"
            r, _, _ = select.select([fd], [], [], 0.05)
            if not r:
                return "esc"
            third = os.read(fd, 1).decode("utf-8", "replace")
            return {"A": "up", "B": "down"}.get(third, "esc")
        if ch in ("\r", "\n"):
            return "enter"
        if ch == "\x03":
            raise KeyboardInterrupt
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def interactive_select(
    updates: list[Update],
    *,
    read_key=None,
    out=None,
) -> list[Update] | None:
    """Selecteur plein ecran minimaliste (stdlib pur, POSIX) : les mises a
    jour a ecrire sont cochees par defaut ; l'utilisateur decoche ce qu'il ne
    veut pas avant de valider.

    Espace coche/decoche, a/n coche tout/rien, ↑/↓ (ou j/k) naviguent,
    entree valide, q/esc quitte sans rien ecrire (retour None).

    `read_key` et `out` sont injectables pour tester sans terminal reel."""
    if not updates:
        return []
    out = out or sys.stderr
    read_key = read_key or _read_key
    state = [True] * len(updates)
    cursor = 0

    tool_w = max(len(u.tool) for u in updates)
    old_w = max((len(u.old_version or "—") for u in updates), default=1)
    new_w = max(len(u.new_version) for u in updates)

    def frame() -> list[str]:
        checked = sum(state)
        title = (
            ui.bold("Mises à jour à appliquer")
            + " "
            + ui.dim(f"— {checked}/{len(updates)} cochée(s)")
        )
        lines = [title]
        for i, (u, on) in enumerate(zip(updates, state)):
            cur = "›" if i == cursor else " "
            chk = "[x]" if on else "[ ]"
            old = u.old_version or "—"
            prefix = f"{cur} {chk} {ui.UP}"
            if i == cursor:
                prefix = ui.paint(prefix, ui.BOLD, ui.CYAN)
            elif on:
                prefix = ui.good(prefix)
            else:
                prefix = ui.dim(prefix)
            lines.append(
                f"{prefix} {u.tool:<{tool_w}}  {old:>{old_w}} "
                f"{ui.dim('→')} {ui.accent(u.new_version.ljust(new_w))}  "
                f"{ui.dim(f'[{u.mode}]')}"
            )
        lines.append(
            ui.dim(
                "espace : cocher · a : tout · n : rien · ↑/↓ : naviguer · "
                "entrée : écrire · q : quitter"
            )
        )
        return lines

    painted: list[str] = []

    def draw(first: bool) -> None:
        nonlocal painted
        lines = frame()
        if first:
            out.write("\n" + "\n".join("  " + l for l in lines) + "\n")
        else:
            # Remonter d'EXACTEMENT le nombre de lignes peintes : le trace
            # precedent laisse le curseur une ligne SOUS le bloc (chaque
            # ligne ecrite se termine par \n). Avec N-1 le bloc etait
            # reecrit une ligne plus bas, laissant un titre residuel qui
            # s'empilait a chaque touche (fleches, espace...).
            out.write(f"\x1b[{len(painted)}A")
            for line in lines:
                out.write("\r\x1b[2K  " + line + "\n")
        out.flush()
        painted = lines

    draw(True)
    while True:
        key = read_key()
        if key in ("q", "Q", "esc"):
            return None
        if key in ("up", "k"):
            cursor = (cursor - 1) % len(updates)
        elif key in ("down", "j"):
            cursor = (cursor + 1) % len(updates)
        elif key == " ":
            state[cursor] = not state[cursor]
        elif key in ("a", "A"):
            state = [True] * len(updates)
        elif key in ("n", "N"):
            state = [False] * len(updates)
        elif key == "enter":
            return [u for u, on in zip(updates, state) if on]
        draw(False)


def checklist(
    items: list[tuple[str, str, bool]],
    *,
    title: str,
    read_key=None,
    out=None,
) -> list[bool] | None:
    """Page de cases a cocher (stdlib pur, POSIX) — meme mecanique que le
    selecteur de mises a jour : espace coche/decoche, ↑/↓ (ou j/k) naviguent,
    entree valide (retourne l'etat de chaque case), q/esc quitte (None).

    `items` : liste de (libelle, description, coche par defaut) ; `read_key`
    et `out` injectables pour tester sans terminal reel."""
    if not items:
        return []
    out = out or sys.stderr
    read_key = read_key or _read_key
    state = [bool(on) for _, _, on in items]
    cursor = 0
    label_w = max(len(label) for label, _, _ in items)

    def frame() -> list[str]:
        checked = sum(state)
        lines = [
            ui.bold(title) + " " + ui.dim(f"— {checked}/{len(items)} cochée(s)")
        ]
        for i, ((label, desc, _), on) in enumerate(zip(items, state)):
            cur = "›" if i == cursor else " "
            chk = "[x]" if on else "[ ]"
            left = f"{cur} {chk} {label:<{label_w}}"
            if i == cursor:
                line = ui.paint(left, ui.BOLD, ui.CYAN)
            elif on:
                line = ui.good(left)
            else:
                line = ui.dim(left)
            lines.append(f"{line}  {ui.dim(desc)}")
        lines.append(
            ui.dim(
                "espace : cocher · ↑/↓ : naviguer · entrée : valider · q : quitter"
            )
        )
        return lines

    painted: list[str] = []

    def draw(first: bool) -> None:
        nonlocal painted
        lines = frame()
        if first:
            out.write("\n" + "\n".join("  " + l for l in lines) + "\n")
        else:
            # Meme correction que interactive_select : remonter du nombre
            # exact de lignes peintes, sinon le bloc descend d'une ligne a
            # chaque touche et le titre s'empile au-dessus.
            out.write(f"\x1b[{len(painted)}A")
            for line in lines:
                out.write("\r\x1b[2K  " + line + "\n")
        out.flush()
        painted = lines

    draw(True)
    while True:
        key = read_key()
        if key in ("q", "Q", "esc"):
            return None
        if key in ("up", "k"):
            cursor = (cursor - 1) % len(items)
        elif key in ("down", "j"):
            cursor = (cursor + 1) % len(items)
        elif key == " ":
            state[cursor] = not state[cursor]
        elif key == "enter":
            return state
        draw(False)


def confirm(question: str, *, default: bool, indent: str = "") -> bool:
    """Prompt O/n sur stderr ; entree vide → default ; EOF → default."""
    hint = " [O/n] " if default else " [o/N] "
    try:
        sys.stderr.write(
            f"{indent}{ui.paint('?', ui.BOLD)} {question}{ui.dim(hint)}"
        )
        sys.stderr.flush()
        line = sys.stdin.readline()
    except (OSError, EOFError, ValueError):
        return default
    if not line:
        return default
    answer = line.strip().lower()
    if not answer:
        return default
    return answer in ("o", "oui", "y", "yes", "1", "true")


def ask_text(question: str, *, indent: str = "") -> str:
    """Question ouverte sur stderr ; entree vide → "" ; EOF → ""."""
    sys.stderr.write(f"{indent}{ui.paint('?', ui.BOLD)} {question}{ui.dim(' : ')}")
    sys.stderr.flush()
    try:
        line = sys.stdin.readline()
    except (OSError, EOFError, ValueError):
        return ""
    return (line or "").strip()


def interactive_terminal() -> bool:
    """Terminal interactif disponible (POSIX, stdin+stderr sur le tty)."""
    return os.name == "posix" and sys.stdin.isatty() and sys.stderr.isatty()


def ask_action_menu(args: argparse.Namespace) -> tuple[bool, bool, bool]:
    """Ecran de questions du lancement sans argument (terminal interactif).

    Modele « installateur guide » : d'abord une page de cases a cocher pour
    les options du run — ecriture (--write), sha256 des nouveautes (--sha,
    lent), completement des sha256 existants (--fill-sha, lent), commit
    (--commit), duree (--elapsed) — puis les outils a traiter (vide = tous)
    et le tools_dir DevConsole (vide = detection auto), et affichage du plan
    qui sera suivi (« write » est précoché : l'espace le décoche pour rester
    en simple rapport). Retourne (write, sha, commit) pour le flux de
    verification ; en mode fill-sha (qui remplace la verification et n'a pas
    de selecteur) les choix sont poses directement sur args (write/commit/
    fill_sha). args.elapsed et args.tool sont renseignes au passage."""
    ind = "  "
    ui.blank()
    print(
        f"{ind}{ui.bold('check-versions — mode interactif')} "
        f"{ui.dim('(aucune option passée)')}",
        file=sys.stderr,
    )
    for line in (
        "« write » est précoché — espace pour le décocher (simple rapport).",
        "sha256 et commit restent à cocher (lents / effets forts). Validez,",
        "indiquez les outils : le rapport s'affiche, suivi de la sélection si",
        "l'écriture reste cochée.",
    ):
        print(f"{ind}{ui.dim(line)}", file=sys.stderr)
    ui.blank()

    checks = checklist(
        [
            (
                "write",
                "écrire les mises à jour trouvées dans versions.json (--write)",
                True,
            ),
            (
                "sha",
                "calculer les sha256 des nouveautés par téléchargement (--sha, lent)",
                False,
            ),
            (
                "fill_sha",
                "compléter les sha256 manquants des entrées existantes "
                "(--fill-sha, lent)",
                False,
            ),
            (
                "commit",
                "committer registry + copie embarquée après écriture (--commit)",
                False,
            ),
            ("elapsed", "afficher la durée totale (--elapsed)", False),
        ],
        title="Options du run",
    )
    ui.blank()
    if checks is None:
        print(
            f"{ind}{ui.bold('Plan')} "
            f"{ui.dim('─ rapport des mises à jour seul (aucune écriture)')}",
            file=sys.stderr,
        )
        ui.blank()
        return False, False, False
    q_write, q_sha, q_fill, q_commit, q_elapsed = checks
    if q_fill and q_sha:
        q_sha = False
        ui.note(
            "« fill-sha » remplace la vérification des nouveautés : « sha » décoché."
        )
    if (q_sha or q_commit) and not q_write:
        q_write = True
        ui.note(
            "« sha » / « commit » exigent l'écriture : « write » coché automatiquement."
        )
    args.elapsed = args.elapsed or q_elapsed
    if q_fill:
        # Le mode fill n'a ni verification ni selecteur : les choix s'appliquent
        # directement aux args (la branche fill de main() lit args.*).
        args.fill_sha = True
        args.write = args.write or q_write
        args.commit = args.commit or q_commit

    raw = ask_text(
        f"Outils à traiter {ui.dim('— liste csv, vide = tous (ex : node,bun,jq)')}",
        indent=ind,
    )
    parts = [p for p in re.split(r"[,\s]+", raw) if p]
    if parts:
        args.tool = ",".join(parts)

    if not q_fill:
        # Le tools_dir ne sert qu'au controle des versions orphelines apres le
        # rapport ; le mode fill rend avant ce controle (question inutile).
        raw_dir = ask_text(
            f"tools_dir DevConsole "
            f"{ui.dim('— versions installées, vide = détection auto')}",
            indent=ind,
        )
        if raw_dir:
            args.tools_dir = raw_dir

    ui.blank()
    if q_fill:
        plan = "remplissage des sha256 manquants"
        if q_write:
            plan += " → écriture"
            if q_commit:
                plan += " + commit"
        else:
            plan += " (aperçu : cochez « write » pour appliquer)"
    else:
        plan = "rapport des mises à jour"
        if q_write:
            plan += " → sélection → écriture de versions.json"
            if q_sha:
                plan += " + sha256 calculés"
            if q_commit:
                plan += " + commit"
        else:
            plan += " seul (aucune écriture)"
    if args.elapsed:
        plan += " · durée affichée"
    print(f"{ind}{ui.bold('Plan')} {ui.dim('─ ' + plan)}", file=sys.stderr)
    ui.blank()
    return q_write, q_sha, q_commit


# ─── helpers ────────────────────────────────────────────────────────────────


def github_token() -> str | None:
    if token := os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"):
        return token
    try:
        out = subprocess.check_output(
            ["gh", "auth", "token"], text=True, stderr=subprocess.DEVNULL
        )
        return out.strip() or None
    except (OSError, subprocess.CalledProcessError):
        pass

    # Fallback: gh < 2.31 n'a pas "auth token" → lire hosts.yml
    try:
        hosts = Path(
            os.environ.get("GH_CONFIG_DIR", Path.home() / ".config" / "gh")
        ) / "hosts.yml"
        if hosts.is_file() and (
            m := re.search(
                r"(?m)^\s*oauth_token:\s*([^\s]+)\s*$",
                hosts.read_text(encoding="utf-8"),
            )
        ):
            return m.group(1)
    except OSError:
        pass
    return None


def http_get(url: str, *, binary: bool = False) -> Any:
    headers = {"User-Agent": USER_AGENT}
    if "api.github.com" in url:
        headers["Accept"] = "application/vnd.github+json"
        if token := github_token():
            headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = resp.read()
    return data if binary else data.decode("utf-8")


def http_get_json(url: str) -> Any:
    return json.loads(http_get(url))


def parse_version(v: str) -> tuple[int, ...]:
    """Parse un numero de version en tuple comparable (ignore suffixe non numerique)."""
    parts: list[int] = []
    for chunk in re.split(r"[.+_\-]", v.lstrip("v")):
        if chunk.isdigit():
            parts.append(int(chunk))
        elif m := re.match(r"^(\d+)", chunk):
            parts.append(int(m.group(1)))
        else:
            break
    return tuple(parts) if parts else (0,)


def version_gt(a: str, b: str) -> bool:
    return parse_version(a) > parse_version(b)


def max_version(versions: list[str]) -> str:
    return max(versions, key=parse_version)


def version_group(v: str) -> tuple[int, int]:
    """Extrait le tuple (major, minor) d'une version pour le groupement par ligne."""
    parts = parse_version(v)
    major = parts[0] if len(parts) > 0 else 0
    minor = parts[1] if len(parts) > 1 else 0
    return (major, minor)


def substitute_version(template: str, old: str, new: str) -> str:
    """Remplace toutes les occurrences de old par new dans une URL/chemin."""
    if old not in template:
        raise ValueError(f"version {old!r} introuvable dans le template: {template}")
    return template.replace(old, new)


GITHUB_ASSET_RE = re.compile(r"/releases/download/[^/]+/(?P<name>[^/?#]+)$")


def release_asset_name(url: str) -> str | None:
    """Nom du fichier d'une URL d'asset de release GitHub, sinon None.

    Sert a verifier qu'une URL derivee par substitution de version pointe bien
    sur un asset **publie** : un renommage cote amont (ou une substitution sur
    un schema de tag different) produit sinon une URL qui 404, ecrite sans
    bruit dans versions.json."""
    match = GITHUB_ASSET_RE.search(url or "")
    return urllib.parse.unquote(match.group("name")) if match else None


def url_exists(url: str) -> tuple[bool, str]:
    """L'URL repond-elle ? (HEAD, puis GET d'un octet si HEAD est refuse).

    Certains hebergeurs (S3, proxies) renvoient 403/405 sur HEAD : ce n'est pas
    une absence, donc on retente en GET avec `Range` avant de conclure."""
    if not url:
        return True, "vide"
    headers = {"User-Agent": USER_AGENT}
    try:
        request = urllib.request.Request(url, method="HEAD", headers=headers)
        with urllib.request.urlopen(request, timeout=60) as resp:
            return True, f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        if e.code not in (403, 405, 501):
            return False, f"HTTP {e.code}"
    except OSError as e:
        return False, str(e)
    try:
        request = urllib.request.Request(
            url, headers={**headers, "Range": "bytes=0-0"}
        )
        with urllib.request.urlopen(request, timeout=60) as resp:
            return True, f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except OSError as e:
        return False, str(e)


def sha256_url(url: str) -> str:
    digest = hashlib.sha256()
    headers = {"User-Agent": USER_AGENT}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=300) as resp:
        while chunk := resp.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_from_shasums(text: str, filename: str) -> str | None:
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].lstrip("*") == filename:
            return parts[0]
    return None


@dataclass
class Update:
    tool: str
    old_version: str | None
    new_version: str
    entry: dict[str, Any]
    mode: str  # "add" | "replace"


Checker = Callable[[dict[str, Any], argparse.Namespace], list[Update]]


# ─── checkers ────────────────────────────────────────────────────────────────


def make_entry(
    template: dict[str, Any],
    old_ver: str,
    new_ver: str,
    args: argparse.Namespace,
    tool: str = "",
) -> dict[str, Any]:
    """Derive une entry a partir du template (substitution de version) et gere
    sha256 (calcul si --sha, sinon None)."""
    entry = deepcopy(template)
    for key in ("url", "url_windows"):
        url = entry.get(key)
        # Une URL vide signifie « pas d'artefact pour cette plateforme »
        # (ex. spekter 1.4.0, sans build Windows) : ce n'est PAS un template
        # dans lequel substituer la version. La laisser passer faisait lever
        # substitute_version() et avorter le checker entier — la mise à jour
        # était perdue sans que rien ne soit écrit. Le garde strict reste
        # actif pour toute URL non vide.
        if isinstance(url, str) and url:
            entry[key] = substitute_version(url, old_ver, new_ver)
    if args.sha:
        for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
            if entry.get(src):
                ui.progress(f"{tool} : sha256 {src}")
                try:
                    entry[dst] = sha256_url(entry[src])
                except urllib.error.HTTPError as e:
                    ui.warn(f"{tool} : échec sha {src} ({e})")
                    entry[dst] = None
    else:
        for key in ("sha256", "sha256_windows"):
            if key in entry:
                entry[key] = None
    return entry


def check_github_latest(
    tool: str,
    repo: str,
    current: dict[str, Any],
    args: argparse.Namespace,
    *,
    tag_to_version: Callable[[str], str | None] | None = None,
) -> list[Update]:
    """Compare la release GitHub latest a la version max locale."""
    versions = current.get("versions") or {}
    if not versions:
        return []

    latest = http_get_json(f"https://api.github.com/repos/{repo}/releases/latest")
    tag = latest.get("tag_name") or ""
    if tag_to_version:
        new_ver = tag_to_version(tag)
    else:
        new_ver = tag.lstrip("v") if tag else None
    if not new_ver:
        ui.warn(f"{tool} : tag ignoré {tag!r}")
        return []

    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []

    template = versions[old_ver]
    entry = make_entry(template, old_ver, new_ver, args, tool)
    ensure_release_assets(tool, tag, latest, entry)

    return [Update(tool, old_ver, new_ver, entry, "add")]


def ensure_release_assets(
    tool: str, tag: str, release: dict[str, Any], entry: dict[str, Any]
) -> None:
    """Refuse une entree dont une URL ne correspond a aucun asset de la release.

    La version suivante est derivee de la precedente en substituant le numero
    de version dans le **template d'URL** ; ce template ne suit donc que les
    schemas qui ne changent pas d'une release a l'autre. Un asset renomme en
    amont, ou un tag d'un autre schema (calver, `-dev-<sha>`), produirait une
    URL plausible mais inexistante — ecrite telle quelle dans versions.json
    puis en 404 a l'installation. La liste d'assets est deja dans la reponse
    de l'API : la verification ne coute aucune requete supplementaire.

    Levee plutot qu'avertissement : le rapport doit sortir en echec, sinon un
    template perime se lirait « a jour » (cf. compteur d'echecs de `main`)."""
    names = {a.get("name") for a in (release.get("assets") or []) if a.get("name")}
    if not names:
        return
    missing = []
    for key in ("url", "url_windows"):
        url = entry.get(key)
        name = release_asset_name(url) if isinstance(url, str) else None
        if name and name not in names:
            missing.append(f"{key}={name}")
    if missing:
        raise ValueError(
            f"{tool} {tag} : asset(s) absent(s) de la release ({', '.join(missing)}) — "
            f"nom d'asset renomme en amont ou schema de version different : "
            f"mettre a jour le template dans versions.json"
        )


def check_bun(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    def tag_to_version(tag: str) -> str | None:
        # bun-v1.3.14
        m = re.match(r"^bun-v(.+)$", tag)
        return m.group(1) if m else tag.lstrip("v") or None

    return check_github_latest("bun", "oven-sh/bun", current, args, tag_to_version=tag_to_version)


def check_caddy(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("caddy", "caddyserver/caddy", current, args)


def check_mailpit(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("mailpit", "axllent/mailpit", current, args)


def check_composer(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("composer", "composer/composer", current, args)


def check_zed(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("zed", "zed-industries/zed", current, args)


def check_vscodium(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("vscodium", "VSCodium/vscodium", current, args)


def check_tabby(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("tabby", "Eugeny/tabby", current, args)


def check_electerm(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("electerm", "electerm/electerm", current, args)


def check_uniterm(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    # Releases stables ys-ll/uniterm : tag semver "v2.0.1", assets
    # uniterm-linux-amd64-v<ver>.tar.gz et
    # uniterm-windows-amd64-portable-v<ver>.zip.
    #
    # ⚠️ Le depot publie aussi une lignee **calver** ("v2026.06.17") dont le
    # nom vaut "...-alpha" alors que `prerelease` reste false : `/releases/latest`
    # peut donc renvoyer une alpha. `parse_version("2026.06.17")` est superieur
    # a "2.0.1" (comparaison numerique), et la substitution produirait
    # `uniterm-linux-amd64-v2026.06.17.tar.gz` — qui n'existe pas (les assets
    # alpha sont nommes `-dev-<sha>`). On n'accepte donc que le schema semver
    # stable, et `ensure_release_assets` verifie en plus la presence reelle de
    # l'asset.
    #
    # Les builds arm64 existent en amont (linux/windows), mais le registry ne
    # decrit qu'un artefact par OS et DevConsole est construit pour x86_64 :
    # on garde `amd64`, comme pour tous les autres outils.
    semver = re.compile(r"^v(\d+\.\d+\.\d+)$")

    def tag_to_version(tag: str) -> str | None:
        match = semver.match(tag)
        return match.group(1) if match else None

    return check_github_latest(
        "uniterm", "ys-ll/uniterm", current, args, tag_to_version=tag_to_version
    )


def check_oxideterm(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    # Releases stables AnalyseDeCircuit/oxideterm : tag "v2.5.0", assets
    # OxideTerm_<ver>_linux_x64_portable.tar.gz / ..._windows_x64_portable.zip.
    return check_github_latest("oxideterm", "AnalyseDeCircuit/oxideterm", current, args)


def check_spekter(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    # Source de vérité : les tags du repo GitLab hallyhaa/spekter
    # (pas de release officielle publiée, builds hostés sur ce registry).
    versions = current.get("versions") or {}
    if not versions:
        return []

    tags = http_get_json(
        "https://gitlab.com/api/v4/projects/hallyhaa%2Fspekter/repository/tags?per_page=30"
    )
    if not isinstance(tags, list):
        return []
    candidates = []
    for t in tags:
        name = t.get("name", "")
        ver = name[1:] if name.startswith("v") else name
        if ver and all(p.isdigit() for p in ver.split(".")):
            candidates.append(ver)
    if not candidates:
        return []
    new_ver = max(candidates, key=parse_version)
    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []

    template = versions[old_ver]
    entry = make_entry(template, old_ver, new_ver, args, "spekter")
    # mode "build" : le binaire est hébergé sur ce registry (build + release à
    # faire, cf. scripts/update-builds.sh). Pas de X à pourvoir ici.
    return [Update("spekter", old_ver, new_ver, entry, "build")]


def check_go(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    versions = current.get("versions") or {}
    if not versions:
        return []

    data = http_get_json("https://go.dev/dl/?mode=json")
    stable = next((r for r in data if r.get("stable")), None)
    if not stable:
        return []

    # version: "go1.26.5"
    new_ver = stable["version"].removeprefix("go")
    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []

    template = versions[old_ver]
    entry = deepcopy(template)
    files = {f["filename"]: f for f in stable.get("files", [])}

    linux = files.get(f"go{new_ver}.linux-amd64.tar.gz")
    windows = files.get(f"go{new_ver}.windows-amd64.zip")
    if linux:
        entry["url"] = f"https://go.dev/dl/{linux['filename']}"
        entry["sha256"] = linux.get("sha256")
    else:
        entry["url"] = substitute_version(template["url"], old_ver, new_ver)
        entry["sha256"] = None

    if "url_windows" in template:
        if windows:
            entry["url_windows"] = f"https://go.dev/dl/{windows['filename']}"
            entry["sha256_windows"] = windows.get("sha256")
        else:
            entry["url_windows"] = substitute_version(template["url_windows"], old_ver, new_ver)
            entry["sha256_windows"] = None

    if args.sha:
        for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
            if entry.get(src) and not entry.get(dst):
                ui.progress(f"go : sha256 {src}")
                entry[dst] = sha256_url(entry[src])

    return [Update("go", old_ver, new_ver, entry, "add")]


def check_needs_build(
    tool: str,
    repo: str,
    current: dict[str, Any],
    args: argparse.Namespace,
    *,
    tag_regex: str,
    prefix: str,
    buildable: Callable[[str], bool] | None = None,
    rolling: bool = False,
) -> list[Update]:
    """Detect-only pour les outils dont le binaire est produit par un build
    local/CI (php, git Linux) : signale la nouvelle version upstream sans
    deriver les URLs. Le build est declenche par scripts/update-builds.sh.

    Gere le suivi par ligne majeure (ex: PHP 8.3, 8.4, 8.5) : chaque ligne
    suivie est comparee independamment a l'upstream. `rolling=True` pour un
    outil a ligne unique (git) : la version locale la plus recente est
    comparee a la plus recente upstream, sans groupement.
    """
    versions = current.get("versions") or {}
    if not versions:
        return []

    tags = http_get_json(f"https://api.github.com/repos/{repo}/tags?per_page=100")
    stable = [m.group(1) for t in tags if (m := re.match(tag_regex, t["name"]))]
    if not stable:
        return []

    # Ligne unique : le groupement par (major, minor) ne vaudrait que pour des
    # lignes paralleles (PHP). Git incremente le mineur a chaque release
    # (2.54 → 2.55 → 2.56) : chaque nouvelle version est donc un groupe absent
    # en local, jamais compare, et la detection reste muette pour toujours.
    if rolling:
        new_ver = max_version(stable)
        old_ver = max_version(list(versions))
        if not version_gt(new_ver, old_ver):
            return []
        if buildable is not None and not buildable(new_ver):
            return []
        return [Update(tool, old_ver, new_ver, deepcopy(versions[old_ver]), "build")]

    # Index upstream par groupe (major, minor) → meilleure version du groupe
    upstream_by_group: dict[tuple[int, int], str] = {}
    for ver in stable:
        grp = version_group(ver)
        if grp not in upstream_by_group or version_gt(ver, upstream_by_group[grp]):
            upstream_by_group[grp] = ver

    # Index local par groupe → meilleure version du groupe
    current_by_group: dict[tuple[int, int], str] = {}
    for ver in versions:
        grp = version_group(ver)
        if grp not in current_by_group or version_gt(ver, current_by_group[grp]):
            current_by_group[grp] = ver

    updates: list[Update] = []
    for grp, old_ver in sorted(current_by_group.items()):
        new_ver = upstream_by_group.get(grp)
        if not new_ver or not version_gt(new_ver, old_ver):
            continue
        # Certaines builds ne sont resolubles que si l'upstream a deja indexe
        # la version (spc interroge l'endpoint JSON de php.net pour resoudre
        # la source php-src). Si une version est trop fraiche (tag git present
        # mais non indexee par l'API), on la reporte au prochain run plutot que
        # de la signaler puis echouer le build.
        if buildable is not None and not buildable(new_ver):
            continue
        template = versions[old_ver]
        entry = deepcopy(template)
        updates.append(Update(tool, old_ver, new_ver, entry, "build"))

    return updates


def check_php(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    # Tags php-src : php-8.5.9, php-8.6.0alpha3 (exclu par le regex strict),
    # php-8.5.9RC1 (exclu).
    return check_needs_build(
        "php", "php/php-src", current, args,
        tag_regex=r"^php-(\d+\.\d+\.\d+)$",
        prefix="php-",
        buildable=php_buildable,
    )


def php_buildable(ver: str) -> bool:
    """Une version PHP n'est buildable par spc que si php.net l'a deja indexee
    sur son endpoint JSON (source de resolution de spc pour php-src). Une
    version trop fraiche (tag git present mais API pas encore propagee → reponse
    {"error":"Unknown version"}) est reportee au run suivant.
    Echec reseau → False (pas de build sur une version non confirmee)."""
    try:
        data = http_get_json(
            f"https://www.php.net/releases/index.php?json&version={ver}"
        )
    except (OSError, urllib.error.HTTPError, urllib.error.URLError,
            json.JSONDecodeError):
        return False
    return data.get("version") == ver


def check_git(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    # Tags git/git : v2.55.0, v2.55.0-rc2 (exclu par le regex strict).
    # Git incremente le mineur a chaque release : une seule ligne courante,
    # donc comparaison directe de la plus recente (voir rolling=).
    return check_needs_build(
        "git", "git/git", current, args,
        tag_regex=r"^v(\d+\.\d+\.\d+)$",
        prefix="v",
        rolling=True,
    )


def check_node(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    """Met a jour chaque ligne majeure deja presente (24, 22, 20, …)."""
    versions = current.get("versions") or {}
    if not versions:
        return []

    index = http_get_json("https://nodejs.org/dist/index.json")
    majors_present = {parse_version(v)[0] for v in versions}

    best_by_major: dict[int, str] = {}
    for major in majors_present:
        candidates = [
            rel["version"].lstrip("v")
            for rel in index
            if parse_version(rel["version"].lstrip("v"))[0] == major
            and rel.get("lts") not in (False, None)
        ]
        if not candidates:
            candidates = [
                rel["version"].lstrip("v")
                for rel in index
                if parse_version(rel["version"].lstrip("v"))[0] == major
            ]
        if candidates:
            best_by_major[major] = max_version(candidates)

    current_by_major: dict[int, str] = {}
    for ver in versions:
        major = parse_version(ver)[0]
        if major not in current_by_major or version_gt(ver, current_by_major[major]):
            current_by_major[major] = ver

    updates: list[Update] = []
    for major, new_ver in sorted(best_by_major.items(), reverse=True):
        old_ver = current_by_major[major]
        if not version_gt(new_ver, old_ver):
            continue

        template = versions[old_ver]
        entry = deepcopy(template)
        entry["url"] = substitute_version(template["url"], old_ver, new_ver)
        if "url_windows" in template:
            entry["url_windows"] = substitute_version(template["url_windows"], old_ver, new_ver)

        try:
            shasums = http_get(f"https://nodejs.org/dist/v{new_ver}/SHASUMS256.txt")
            linux_name = f"node-v{new_ver}-linux-x64.tar.xz"
            win_name = f"node-v{new_ver}-win-x64.zip"
            entry["sha256"] = sha256_from_shasums(shasums, linux_name)
            if "sha256_windows" in entry:
                entry["sha256_windows"] = sha256_from_shasums(shasums, win_name)
        except urllib.error.HTTPError:
            entry["sha256"] = None
            if "sha256_windows" in entry:
                entry["sha256_windows"] = None
            if args.sha:
                for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
                    if entry.get(src):
                        ui.progress(f"node : sha256 {src}")
                        entry[dst] = sha256_url(entry[src])

        updates.append(Update("node", old_ver, new_ver, entry, "replace"))

    return updates


def check_vscode(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    versions = current.get("versions") or {}
    if not versions:
        return []
    releases = http_get_json("https://update.code.visualstudio.com/api/releases/stable")
    if not releases:
        return []
    new_ver = releases[0]
    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []
    entry = make_entry(versions[old_ver], old_ver, new_ver, args, "vscode")
    return [Update("vscode", old_ver, new_ver, entry, "add")]


def check_postgres(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("postgres", "theseus-rs/postgresql-binaries", current, args)


def check_windterm(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("windterm", "kingToolbox/WindTerm", current, args)


def check_sublime_merge(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    """Detecte la derniere build publiée par sondage du schéma de nommage.

    Sublime Merge n'expose pas d'API publique: les archives sont nommées
    `sublime_merge_build_NNNN_x64.{tar.xz|zip}` avec un numero de build
    incrémental, et les builds publiés restent tous disponibles (pas de trou).
    On sonde donc (HEAD) les builds au-dessus de celui enregistré par
    croissance exponentielle puis dichotomie pour trouver le plus récent
    disponible sans énumérer tout l'espace.

    sha256 non publiés (pas de shasums) : calculés par téléchargement avec
    --sha, sinon None (le flux --fill-sha peut les compléter ensuite).
    """
    versions = current.get("versions") or {}
    builds = [int(v) for v in versions if v.isdigit()]
    if not builds:
        return []
    old_build = max(builds)
    old_ver = str(old_build)

    def build_available(b: int) -> bool:
        url = f"https://download.sublimetext.com/sublime_merge_build_{b}_x64.tar.xz"
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.getcode() == 200
        except urllib.error.HTTPError as e:
            return e.code != 404
        except OSError:
            return False

    if old_build >= 1_000_000:
        ui.warn("sublime_merge : build enregistrée invraisemblable, abandon")
        return []

    # Prospection : double le palier jusqu'au premier build manquant. Les
    # builds etant contigus, le plus recent est dans (lo, hi].
    lo, hi, step = old_build, None, 1
    while True:
        probe = old_build + step
        if probe > 1_000_000:
            return []
        if build_available(probe):
            lo = probe
            step *= 2
        else:
            hi = probe
            break

    while hi - lo > 1:
        mid = (lo + hi) // 2
        if build_available(mid):
            lo = mid
        else:
            hi = mid

    new_ver = str(lo)
    if new_ver == old_ver:
        return []

    entry = make_entry(versions[old_ver], old_ver, new_ver, args, tool="sublime_merge")
    return [Update("sublime_merge", old_ver, new_ver, entry, "add")]


def check_bruno(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("bruno", "usebruno/bruno", current, args)


def check_cloudflared(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("cloudflared", "cloudflare/cloudflared", current, args)


def check_gh(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("gh", "cli/cli", current, args)


def check_jq(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    def tag_to_version(tag: str) -> str | None:
        m = re.match(r"^jq-(.+)$", tag)
        return m.group(1) if m else tag.lstrip("v") or None

    return check_github_latest("jq", "jqlang/jq", current, args, tag_to_version=tag_to_version)


def check_keepassxc(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("keepassxc", "keepassxreboot/keepassxc", current, args)


def check_drawio(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    # draw.io Desktop (jgraph/drawio-desktop). Tags vX.Y.Z ; URLs : tag + nom
    # d'asset portent la version sans le "v" (drawio-x86_64-<v>.AppImage /
    # draw.io-<v>-windows.zip) — la substitution générique couvre les deux
    # occurrences (v<v> du tag repris tel quel). Sha256 à calculer via
    # --sha (téléchargement) ou --fill-sha.
    return check_github_latest("drawio", "jgraph/drawio-desktop", current, args)


def check_onlyoffice(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    # ONLYOFFICE Desktop Editors (ONLYOFFICE/DesktopEditors). Tags vX.Y.Z ;
    # assets DesktopEditors-x86_64.AppImage / DesktopEditors_x64.exe.
    # La substitution générique couvre les URLs/versionnées.
    return check_github_latest("onlyoffice", "ONLYOFFICE/DesktopEditors", current, args)


def check_gimp(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    # GIMP : tags GitLab GNOME/gimp sous la forme GIMP_3_2_8. Pas de release
    # GitHub ; les binaires officiels sont sur download.gimp.org (AppImage
    # Linux x86_64 + installeur Inno Windows). La substitution générique
    # réécrit les deux URLs/sha : on force le recalcul des sha256.
    versions = current.get("versions") or {}
    if not versions:
        return []

    tags = http_get_json(
        "https://gitlab.gnome.org/api/v4/projects/GNOME%2Fgimp/repository/tags?per_page=30"
    )
    if not isinstance(tags, list):
        return []
    candidates: list[str] = []
    for t in tags:
        name = str(t.get("name", ""))
        m = re.match(r"^GIMP_(\d+)_(\d+)_(\d+)$", name)
        if m:
            candidates.append(f"{m.group(1)}.{m.group(2)}.{m.group(3)}")
    if not candidates:
        return []

    new_ver = max(candidates, key=parse_version)
    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []

    template = versions[old_ver]
    entry = deepcopy(template)
    # Les URLs officielles portent la série mineure dans le chemin (v3.2/...).
    major_minor = ".".join(new_ver.split(".")[:2])
    old_major_minor = ".".join(old_ver.split(".")[:2])
    entry["url"] = template["url"].replace(
        f"/v{old_major_minor}/", f"/v{major_minor}/"
    ).replace(old_ver, new_ver)
    if isinstance(template.get("url_windows"), str):
        entry["url_windows"] = template["url_windows"].replace(
            f"/v{old_major_minor}/", f"/v{major_minor}/"
        ).replace(old_ver, new_ver)
    for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
        if entry.get(src):
            if args.sha:
                ui.progress(f"gimp : sha256 {src}")
                try:
                    entry[dst] = sha256_url(entry[src])
                except (urllib.error.HTTPError, urllib.error.URLError, OSError) as e:
                    ui.warn(f"gimp : échec sha {src} ({e})")
                    entry[dst] = None
            else:
                entry[dst] = None
    return [Update("gimp", old_ver, new_ver, entry, "add")]


def check_lazygit(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("lazygit", "jesseduffield/lazygit", current, args)


def check_mkcert(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("mkcert", "FiloSottile/mkcert", current, args)


def check_maven(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    def tag_to_version(tag: str) -> str | None:
        m = re.match(r"^maven-(\d+\.\d+\.\d+)$", tag)
        return m.group(1) if m else None

    return check_github_latest("maven", "apache/maven", current, args, tag_to_version=tag_to_version)


def check_uv(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    return check_github_latest("uv", "astral-sh/uv", current, args)


def check_redis(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    """Detect-only : le binaire provient du fork becomeliminal/redis (musl).

    Le fork n'a pas d'API fiable pour la detection automatique. Cette
    fonction signale les nouvelles versions upstream (redis/redis) sans
    deriver les URLs — le rebuild du fork est manuel. Redis ne suit qu'une
    ligne a la fois : une seule ligne courante, donc comparaison directe de
    la plus recente (voir rolling=), sinon un passage 7.4 -> 8.0 passerait
    inapercu (chaque version mineure est un nouveau groupe).
    """
    return check_needs_build(
        "redis", "redis/redis", current, args,
        tag_regex=r"^(\d+\.\d+\.\d+)$",
        prefix="",
        rolling=True,
    )


def check_sqlite(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    """Detecte les nouvelles versions via la page de téléchargement sqlite.org.

    sqlite.org n'expose pas d'API stable : on parse le commentaire CSV embarqué
    dans download.html (PRODUCT,VERSION,RELATIVE-URL,SIZE,SHA3-HASH). Les URLs
    changent d'année (`/2026/`) et le nom de fichier encode la version
    (3.X.Y → 3XXYY00) : on dérive donc les URLs complètes directement du
    RELATIVE-URL plutôt que par substitution.

    Binaire Linux en mode "build" : les outils officiels sqlite.org
    (sqlite-tools-linux-x64) sont liés dynamiquement contre une glibc récente
    (≥ 2.38) et ne démarrent pas sur les systèmes plus anciens (ex. Ubuntu
    22.04 / glibc 2.35). On produit donc un binaire musl **statique**
    (scripts/build-sqlite.sh) publié en release `sqlite-<ver>`, à l'instar de
    git/redis. Le binaire Windows sqlite.org reste utilisé tel quel
    (auto-suffisant, pas de glibc).

    sqlite.org ne publie que des SHA3-256 (incompatibles avec le sha256 du
    registre) : les sha256 sont calculés par téléchargement uniquement avec
    --sha, sinon laissés vides (l'entrée fonctionne sans, comme mongodb).
    """
    versions = current.get("versions") or {}
    if not versions:
        return []

    html = http_get("https://www.sqlite.org/download.html")
    # Ligne CSV : PRODUCT,VERSION,RELATIVE-URL,SIZE-IN-BYTES,SHA3-HASH
    rel = {}
    for line in html.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 3 and parts[2].startswith("20") and "/sqlite-tools-" in parts[2]:
            name = parts[2].split("/")[-1]
            if name.startswith("sqlite-tools-linux-x64-"):
                rel["linux"] = parts[2]
            elif name.startswith("sqlite-tools-win-x64-"):
                rel["win"] = parts[2]

    if "linux" not in rel:
        ui.warn("sqlite : liens sqlite-tools-linux-x64 introuvables dans download.html")
        return []

    m = re.search(r"sqlite-tools-linux-x64-(\d{6,8})\.zip", rel["linux"])
    if not m:
        ui.warn("sqlite : version inparseable dans l'URL")
        return []
    # Encodage 3XXYYZZ → X.Y.Z
    code = m.group(1)
    new_ver = f"{code[0]}.{int(code[1:3])}.{int(code[3:5])}"

    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []

    template = versions[old_ver]
    entry = deepcopy(template)
    # URL linux laissée en placeholder : le mode "build" la remplace par
    # l'artefact statique publié (release sqlite-<ver>) via update-builds.sh.
    entry["url"] = f"https://www.sqlite.org/{rel['linux']}"

    if "url_windows" in entry:
        if "win" in rel:
            entry["url_windows"] = f"https://www.sqlite.org/{rel['win']}"
        else:
            ui.warn("sqlite : pas de lien win-x64 ; sha256_windows non calculable")
            entry["url_windows"] = None

    return [Update("sqlite", old_ver, new_ver, entry, "build")]


def check_mongodb(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    """Detecte les nouvelles versions via les tags de mongodb/mongo.

    Les tags suivent le format ``r<version>`` (ex: ``r8.3.8``). Les pre-releases
    (alpha, rc) sont exclues. Les URLs sont derivees du pattern CDN
    ``fastdl.mongodb.org``. Les sha256 ne sont pas fournis par MongoDB :
    utiliser ``--sha`` pour les calculer.
    """
    versions = current.get("versions") or {}
    if not versions:
        return []

    tags = http_get_json("https://api.github.com/repos/mongodb/mongo/tags?per_page=100")
    stable = []
    for t in tags:
        m = re.match(r"^r(\d+\.\d+\.\d+)$", t["name"])
        if m:
            stable.append(m.group(1))
    if not stable:
        return []

    current_by_major: dict[int, str] = {}
    for ver in versions:
        major = parse_version(ver)[0]
        if major not in current_by_major or version_gt(ver, current_by_major[major]):
            current_by_major[major] = ver

    best_by_major: dict[int, str] = {}
    for ver in stable:
        major = parse_version(ver)[0]
        if major not in best_by_major or version_gt(ver, best_by_major[major]):
            best_by_major[major] = ver

    updates: list[Update] = []
    for major, new_ver in sorted(best_by_major.items()):
        old_ver = current_by_major.get(major)
        if not old_ver or not version_gt(new_ver, old_ver):
            continue

        entry = deepcopy(versions[old_ver])
        entry["url"] = (
            f"https://fastdl.mongodb.org/linux/"
            f"mongodb-linux-x86_64-ubuntu2204-{new_ver}.tgz"
        )
        if "url_windows" in entry:
            entry["url_windows"] = (
                f"https://fastdl.mongodb.org/windows/"
                f"mongodb-windows-x86_64-{new_ver}.zip"
            )

        for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
            if entry.get(src):
                if args.sha:
                    ui.progress(f"mongodb : sha256 {src}")
                    try:
                        entry[dst] = sha256_url(entry[src])
                    except urllib.error.HTTPError as e:
                        ui.warn(f"mongodb : échec sha {src} ({e})")
                        entry[dst] = None
                else:
                    entry[dst] = None

        updates.append(Update("mongodb", old_ver, new_ver, entry, "add"))

    return updates


def check_rust(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    versions = current.get("versions") or {}
    if not versions:
        return []

    text = http_get("https://static.rust-lang.org/dist/channel-rust-stable.toml")
    m = re.search(r'\[pkg\.rust\]\s*version = "([^"]+)"', text)
    if not m:
        return []
    # "1.97.1 (8bab26f4f 2026-07-14)" → "1.97.1"
    new_ver = m.group(1).split()[0]
    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []

    entry = deepcopy(versions[old_ver])
    for key, triple, dst in (
        ("url", "x86_64-unknown-linux-gnu", "sha256"),
        ("url_windows", "x86_64-pc-windows-msvc", "sha256_windows"),
    ):
        if key not in entry or not isinstance(entry[key], str):
            continue
        entry[key] = substitute_version(entry[key], old_ver, new_ver)
        hm = re.search(
            r"\[pkg\.rust\.target\." + re.escape(triple) + r"\]\s*(?:[^\[]*?)xz_hash = \"([0-9a-f]+)\"",
            text,
        )
        if hm:
            entry[dst] = hm.group(1)
        elif args.sha:
            entry[dst] = sha256_url(entry[key])
        else:
            entry[dst] = None

    return [Update("rust", old_ver, new_ver, entry, "add")]


def check_jdk(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    versions = current.get("versions") or {}
    if not versions:
        return []

    current_by_feature: dict[int, str] = {}
    for ver in versions:
        feature = parse_version(ver)[0]
        if feature not in current_by_feature or version_gt(ver, current_by_feature[feature]):
            current_by_feature[feature] = ver

    updates: list[Update] = []
    for feature in sorted(current_by_feature):
        try:
            linux = http_get_json(
                f"https://api.adoptium.net/v3/assets/latest/{feature}/hotspot"
                "?architecture=x64&image_type=jdk&os=linux&project=jdk"
            )
            windows = http_get_json(
                f"https://api.adoptium.net/v3/assets/latest/{feature}/hotspot"
                "?architecture=x64&image_type=jdk&os=windows&project=jdk"
            )
        except urllib.error.HTTPError:
            continue
        if not linux or not windows:
            continue

        m = re.match(r"^jdk-(\d+\.\d+\.\d+)\+(\d+)$", linux[0]["release_name"])
        if not m:
            continue
        new_ver = m.group(1)
        old_ver = current_by_feature[feature]
        if not version_gt(new_ver, old_ver):
            continue

        entry = deepcopy(versions[old_ver])
        linux_pkg = linux[0]["binary"]["package"]
        entry["url"] = linux_pkg["link"]
        entry["sha256"] = linux_pkg.get("checksum")
        if "url_windows" in entry:
            windows_pkg = windows[0]["binary"]["package"]
            entry["url_windows"] = windows_pkg["link"]
            entry["sha256_windows"] = windows_pkg.get("checksum")
        updates.append(Update("jdk", old_ver, new_ver, entry, "replace"))

    return updates


def check_python(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    versions = current.get("versions") or {}
    if not versions:
        return []

    release = http_get_json(
        "https://api.github.com/repos/astral-sh/python-build-standalone/releases/latest"
    )
    tag = release.get("tag_name") or ""
    assets = {a["name"] for a in release.get("assets", [])}
    if not tag or not assets:
        return []

    asset_re = re.compile(
        r"^cpython-(\d+\.\d+\.\d+)\+\d{8}-([a-zA-Z0-9_.-]+)-install_only\.tar\.gz$"
    )
    platform_re = re.compile(r"cpython-[\d.]+\+\d{8}-(.+)-install_only\.tar\.gz")

    majors = {version_group(v) for v in versions}
    current_by_major: dict[tuple[int, int], str] = {}
    for ver in versions:
        major = version_group(ver)
        if major not in current_by_major or version_gt(ver, current_by_major[major]):
            current_by_major[major] = ver

    best_by_major: dict[tuple[int, int], str] = {}
    for name in assets:
        m = asset_re.match(name)
        if not m:
            continue
        major = version_group(m.group(1))
        if major not in majors:
            continue
        if major not in best_by_major or version_gt(m.group(1), best_by_major[major]):
            best_by_major[major] = m.group(1)

    if not best_by_major:
        return []

    try:
        shasums = http_get(
            f"https://github.com/astral-sh/python-build-standalone/releases/download/{tag}/SHA256SUMS"
        )
    except urllib.error.HTTPError:
        shasums = None

    updates: list[Update] = []
    for major, new_ver in sorted(best_by_major.items()):
        old_ver = current_by_major[major]
        if not version_gt(new_ver, old_ver):
            continue

        entry = deepcopy(versions[old_ver])
        for key in ("url", "url_windows"):
            if key not in entry or not isinstance(entry[key], str):
                continue
            pm = platform_re.search(entry[key])
            platform = pm.group(1) if pm else None
            asset_name = (
                f"cpython-{new_ver}+{tag}-{platform}-install_only.tar.gz" if platform else None
            )
            if asset_name and asset_name not in assets:
                fallback = (
                    "x86_64-unknown-linux-gnu"
                    if platform and platform.endswith("unknown-linux-gnu")
                    else "x86_64-pc-windows-msvc"
                )
                asset_name = f"cpython-{new_ver}+{tag}-{fallback}-install_only.tar.gz"
            if not asset_name or asset_name not in assets:
                continue
            entry[key] = (
                f"https://github.com/astral-sh/python-build-standalone/releases/download/{tag}/{asset_name}"
            )
            dst = "sha256" if key == "url" else "sha256_windows"
            if shasums:
                entry[dst] = sha256_from_shasums(shasums, asset_name)
            elif args.sha:
                entry[dst] = sha256_url(entry[key])
            else:
                entry[dst] = None

        updates.append(Update("python", old_ver, new_ver, entry, "add"))

    return updates


def check_mariadb(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    versions = current.get("versions") or {}
    if not versions:
        return []

    current_by_major: dict[str, str] = {}
    for ver in versions:
        parts = parse_version(ver)
        major = f"{parts[0]}.{parts[1]}" if len(parts) >= 2 else ver
        if major not in current_by_major or version_gt(ver, current_by_major[major]):
            current_by_major[major] = ver

    updates: list[Update] = []
    for major, old_ver in current_by_major.items():
        try:
            data = http_get_json(f"https://downloads.mariadb.org/rest-api/mariadb/{major}/")
        except urllib.error.HTTPError:
            continue
        releases = data.get("releases") or {}
        candidates = [v for v in releases if re.match(r"^\d+\.\d+\.\d+$", v)]
        if not candidates:
            continue
        new_ver = max_version(candidates)
        if not version_gt(new_ver, old_ver):
            continue

        entry = deepcopy(versions[old_ver])
        entry["url"] = substitute_version(entry["url"], old_ver, new_ver)
        if "url_windows" in entry:
            entry["url_windows"] = substitute_version(entry["url_windows"], old_ver, new_ver)

        linux_sha = next(
            (
                f.get("checksum", {}).get("sha256sum")
                for f in releases[new_ver].get("files", [])
                if f.get("file_name") == f"mariadb-{new_ver}-linux-systemd-x86_64.tar.gz"
            ),
            None,
        )
        entry["sha256"] = linux_sha
        if not linux_sha and args.sha:
            entry["sha256"] = sha256_url(entry["url"])

        if "sha256_windows" in entry:
            entry["sha256_windows"] = sha256_url(entry["url_windows"]) if args.sha else None

        updates.append(Update("mariadb", old_ver, new_ver, entry, "add"))

    return updates


def check_mysql(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    """Detecte les nouveaux patchs MySQL via les tags GitHub mysql/mysql-server.

    Oracle n'expose pas d'API publique stable pour lister les versions MySQL
    (le CDN cdn.mysql.com et dev.mysql.com tombent regulierement). Les tags du
    depot officiel mysql/mysql-server suivent la nomenclature `mysql-X.Y.Z`
    pour chaque release (p.ex. mysql-8.4.11), doublonnes par `mysql-cluster-*`
    qui sont ignores ici. Les tags ne portent pas de checksum : le sha256 est
    calcule par telechargement avec --sha, sinon laisse a null.
    """
    versions = current.get("versions") or {}
    if not versions:
        return []

    current_by_major: dict[str, str] = {}
    for ver in versions:
        parts = parse_version(ver)
        major = f"{parts[0]}.{parts[1]}" if len(parts) >= 2 else ver
        if major not in current_by_major or version_gt(ver, current_by_major[major]):
            current_by_major[major] = ver

    # Paginer les tags GitHub jusqu'a couvrir toutes les series presentes.
    latest_by_major: dict[str, str] = {}
    page = 1
    while page <= 10:
        try:
            tags = http_get_json(
                f"https://api.github.com/repos/mysql/mysql-server/tags?per_page=100&page={page}"
            )
        except urllib.error.HTTPError:
            break
        if not tags:
            break
        for tag in tags:
            name = tag.get("name") or ""
            m = re.fullmatch(r"mysql-(\d+)\.(\d+)\.(\d+)", name)
            if not m:
                continue  # mysql-cluster-*, prereleases, etc.
            major = f"{int(m.group(1))}.{int(m.group(2))}"
            ver = f"{int(m.group(1))}.{int(m.group(2))}.{int(m.group(3))}"
            cur = latest_by_major.get(major)
            if cur is None or version_gt(ver, cur):
                latest_by_major[major] = ver
        if len(tags) < 100:
            break
        page += 1

    updates: list[Update] = []
    for major, old_ver in current_by_major.items():
        new_ver = latest_by_major.get(major)
        if not new_ver or not version_gt(new_ver, old_ver):
            continue
        entry = make_entry(versions[old_ver], old_ver, new_ver, args, tool="mysql")
        updates.append(Update("mysql", old_ver, new_ver, entry, "add"))

    # Nouvelle serie : propose la serie X.Y la plus recente absente du registry,
    # uniquement si elle depasse la version max globale (evite de reproposer des
    # series EOL/anciennes manquantes comme 5.x ou 9.6 apres adoption de 26.7).
    overall_max = max_version(list(versions))
    new_series = {
        m: v
        for m, v in latest_by_major.items()
        if m not in current_by_major and version_gt(v, overall_max)
    }
    if new_series:
        new_major, new_ver = max(new_series.items(), key=lambda kv: parse_version(kv[1]))

        def _new_series_url(tmpl: str, major: str, ver: str) -> str:
            url = re.sub(r"MySQL-\d+\.\d+", f"MySQL-{major}", tmpl)
            return re.sub(r"mysql-\d+\.\d+\.\d+", f"mysql-{ver}", url)

        template_ver = max_version(list(versions))
        entry = deepcopy(versions[template_ver])
        entry["url"] = _new_series_url(entry.get("url", ""), new_major, new_ver)
        if entry.get("url_windows"):
            entry["url_windows"] = _new_series_url(entry["url_windows"], new_major, new_ver)
        if args.sha:
            for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
                url = entry.get(src)
                if not url:
                    continue
                ui.progress(f"mysql : sha256 {src}")
                try:
                    entry[dst] = sha256_url(url)
                except urllib.error.HTTPError as e:
                    ui.warn(f"mysql : échec sha {src} ({e})")
                    entry[dst] = None
        else:
            for key in ("sha256", "sha256_windows"):
                if key in entry:
                    entry[key] = None

        def _url_ok(url: str) -> bool:
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    return resp.status == 200
            except Exception:
                return False

        if not _url_ok(entry["url"]):
            ui.warn(f"mysql : série {new_major} ignorée, {entry['url']} introuvable")
        elif entry.get("url_windows") and not _url_ok(entry["url_windows"]):
            ui.warn(f"mysql : série {new_major} ignorée, {entry['url_windows']} introuvable")
        else:
            updates.insert(0, Update("mysql", None, new_ver, entry, "add"))

    return updates


def check_android_studio(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    """Detecte la version stable d'Android Studio.

    La page https://developer.android.com/studio est rendue cote serveur avec
    les liens ide-zips du build stable courant:
      https://edgedl.me.gvt1.com/android/studio/ide-zips/{version}/android-studio-{codename}-linux.tar.gz
    """
    versions = current.get("versions") or {}
    if not versions:
        return []

    html = http_get("https://developer.android.com/studio")
    links = re.findall(
        r"(https://[a-z0-9.-]*gvt1\.com/android/studio/ide-zips/"
        r"(\d+(?:\.\d+)+)/android-studio-[a-z0-9]+-linux\.tar\.gz)",
        html,
    )
    if not links:
        return []

    url = max(links, key=lambda m: parse_version(m[1]))[0]
    m_ver = re.search(r"ide-zips/(\d+(?:\.\d+)+)/", url)
    if not m_ver:
        return []
    new_ver = m_ver.group(1)

    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []

    entry = deepcopy(versions[old_ver])
    entry["url"] = url
    if isinstance(entry.get("url_windows"), str):
        entry["url_windows"] = url.replace("-linux.tar.gz", "-windows.zip")

    for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
        if entry.get(src):
            if args.sha:
                ui.progress(f"android_studio : sha256 {src}")
                try:
                    entry[dst] = sha256_url(entry[src])
                except urllib.error.HTTPError as e:
                    ui.warn(f"android_studio : échec sha {src} ({e})")
                    entry[dst] = None
            else:
                entry[dst] = None

    return [Update("android_studio", old_ver, new_ver, entry, "add")]


def check_android_sdk(current: dict[str, Any], args: argparse.Namespace) -> list[Update]:
    """Detecte le dernier API level Android et les cmdline-tools.

    Le registre versionne android_sdk par API level (35, 36, ...). La source est
    le repository XML de Google (repository2-3.xml): platforms;android-NN pour
    l'API level, et le paquet cmdline-tools;latest pour l'archive sdkmanager.
    """
    versions = current.get("versions") or {}
    if not versions:
        return []

    xml = http_get("https://dl.google.com/android/repository/repository2-3.xml")
    apis = [int(a) for a in re.findall(r'path="platforms;android-(\d+)"', xml)]
    if not apis:
        return []

    new_ver = str(max(apis))
    old_ver = max_version(list(versions))
    if not version_gt(new_ver, old_ver):
        return []

    seg = re.search(
        r'<remotePackage path="cmdline-tools;latest">.*?</remotePackage>', xml, re.S
    )
    linux_tools = win_tools = None
    if seg:
        ml = re.search(
            r"<url>commandlinetools-linux-(\d+)_latest\.zip</url>", seg.group(0)
        )
        mw = re.search(
            r"<url>commandlinetools-win-(\d+)_latest\.zip</url>", seg.group(0)
        )
        linux_tools = ml.group(1) if ml else None
        win_tools = mw.group(1) if mw else None
    if not linux_tools:
        return []

    entry = deepcopy(versions[old_ver])
    entry["url"] = (
        f"https://dl.google.com/android/repository/"
        f"commandlinetools-linux-{linux_tools}_latest.zip"
    )
    if isinstance(entry.get("url_windows"), str) and win_tools:
        entry["url_windows"] = (
            f"https://dl.google.com/android/repository/"
            f"commandlinetools-win-{win_tools}_latest.zip"
        )

    for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
        if entry.get(src):
            if args.sha:
                ui.progress(f"android_sdk : sha256 {src}")
                try:
                    entry[dst] = sha256_url(entry[src])
                except urllib.error.HTTPError as e:
                    ui.warn(f"android_sdk : échec sha {src} ({e})")
                    entry[dst] = None
            else:
                entry[dst] = None

    return [Update("android_sdk", old_ver, new_ver, entry, "add")]


CHECKERS: dict[str, Checker] = {
    "node": check_node,
    "bun": check_bun,
    "caddy": check_caddy,
    "mailpit": check_mailpit,
    "composer": check_composer,
    "zed": check_zed,
    "vscodium": check_vscodium,
    "tabby": check_tabby,
    "electerm": check_electerm,
    "uniterm": check_uniterm,
    "oxideterm": check_oxideterm,
    "spekter": check_spekter,
    "go": check_go,
    "php": check_php,
    "git": check_git,
    "python": check_python,
    "vscode": check_vscode,
    "jdk": check_jdk,
    "rust": check_rust,
    "postgres": check_postgres,
    "mariadb": check_mariadb,
    "mysql": check_mysql,
    "windterm": check_windterm,
    "sublime_merge": check_sublime_merge,
    "bruno": check_bruno,
    "cloudflared": check_cloudflared,
    "gh": check_gh,
    "jq": check_jq,
    "keepassxc": check_keepassxc,
    "drawio": check_drawio,
    "onlyoffice": check_onlyoffice,
    "gimp": check_gimp,
    "lazygit": check_lazygit,
    "mkcert": check_mkcert,
    "maven": check_maven,
    "uv": check_uv,
    "redis": check_redis,
    "mongodb": check_mongodb,
    "sqlite": check_sqlite,
    "android_studio": check_android_studio,
    "android_sdk": check_android_sdk,
}

# ─── apply / main ────────────────────────────────────────────────────────────


def fill_missing_shas(data: dict[str, Any], tools: list[str]) -> list[str]:
    """Calcule les sha256 manquants (None/"") des entrees existantes.

    Passe independante des checkers : telecharge chaque URL pour calculer le
    hash des entrees deja presentes dans versions.json dont le sha256 (ou
    sha256_windows) est vide. Retourne la liste des hashes remplis, sous la
    forme « <outil> <version> » (vide si rien a faire) — le libelle sert au
    message de commit de --commit, le nombre s'en deduit.
    """
    filled: list[str] = []
    for name, tool in (data.get("tools") or {}).items():
        if tools and name not in tools:
            continue
        for ver, entry in (tool.get("versions") or {}).items():
            if not isinstance(entry, dict):
                continue
            for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
                url = entry.get(src)
                if not isinstance(url, str) or not url:
                    continue
                if entry.get(dst):
                    continue
                ui.progress(f"{name} {ver} : sha256 {src}")
                try:
                    entry[dst] = sha256_url(url)
                    filled.append(f"{name} {ver}")
                except (urllib.error.HTTPError, OSError) as e:
                    ui.warn(f"{name} {ver} : échec sha {src} ({e})")
    return filled


def fill_update_shas(updates: list[Update]) -> int:
    """Calcule a la volee les sha256 manquants des updates choisies (mode
    interactif : proposition faite avant l'ecriture). Retourne le nombre de
    hashes calcules ; les echecs laissent le champ vide (l'ecriture reste
    possible, comme avec --sha en cas d'echec)."""
    filled = 0
    for u in updates:
        for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows")):
            url = u.entry.get(src)
            if isinstance(url, str) and url and not u.entry.get(dst):
                ui.progress(f"{u.tool} {u.new_version} : sha256 {src}")
                try:
                    u.entry[dst] = sha256_url(url)
                    filled += 1
                except (urllib.error.HTTPError, OSError) as e:
                    ui.warn(f"{u.tool} : échec sha {src} ({e})")
    return filled


def apply_updates(data: dict[str, Any], updates: list[Update]) -> dict[str, Any]:
    out = deepcopy(data)
    tools = out.setdefault("tools", {})

    for upd in updates:
        tool = tools.setdefault(upd.tool, {"versions": {}})
        versions: dict[str, Any] = tool.setdefault("versions", {})

        if upd.mode == "replace" and upd.old_version and upd.old_version in versions:
            # Remplace la cle (nouvelle version) en conservant l'ordre relatif
            new_versions: dict[str, Any] = {}
            for ver, meta in versions.items():
                if ver == upd.old_version:
                    new_versions[upd.new_version] = upd.entry
                else:
                    new_versions[ver] = meta
            tool["versions"] = new_versions
        else:
            # Inserer en tete
            tool["versions"] = {upd.new_version: upd.entry, **versions}

    return sort_versions_data(out)


def sort_versions_data(data: dict[str, Any]) -> dict[str, Any]:
    """Trie les versions de chaque outil par ordre semantique decroissant
    (newest first), coherent avec list_versions() cote Rust, pour que
    versions.json reste lisible et stable a chaque ecriture."""
    out = deepcopy(data)
    for tool in (out.get("tools") or {}).values():
        versions = tool.get("versions")
        if not isinstance(versions, dict) or not versions:
            continue
        tool["versions"] = {
            v: versions[v]
            for v in sorted(versions, key=parse_version, reverse=True)
        }
    return out


# ─── detection du tools_dir DevConsole ───────────────────────────────────────

def find_portable_root() -> Path | None:
    """Replique la logique Rust (utils/paths.rs) : un repertoire contenant un
    fichier `.portable` marque la racine d'une cle USB pour DevConsole."""
    start = Path(__file__).resolve()
    for d in (start, *start.parents):
        if (d / ".portable").is_file():
            return d
    return None


def read_settings_tools_dir() -> Path | None:
    """Lit un toolsDir personnalise dans les settings DevConsole (si present)."""
    candidates = [
        Path.home() / ".config" / "devconsole" / "config" / "devconsole.settings.json",
        Path.home() / ".local" / "share" / "devconsole" / "config" / "devconsole.settings.json",
        Path.home() / ".config" / "devconsole" / "devconsole.settings.json",
    ]
    for p in candidates:
        try:
            if p.is_file():
                cfg = json.loads(p.read_text(encoding="utf-8"))
                v = (cfg.get("toolsDir") or "").strip()
                if v:
                    return Path(v)
        except (OSError, json.JSONDecodeError):
            continue
    return None


def default_tools_dir() -> Path | None:
    """Resout le tools_dir DevConsole utilise par le script (autorise l'override
    DEVCONSOLE_TOOLS_DIR puis l'auto-detection, a defaut None)."""
    if env := os.environ.get("DEVCONSOLE_TOOLS_DIR"):
        return Path(env)
    root = find_portable_root()
    if root is not None:
        return root / "data" / "tools"
    if custom := read_settings_tools_dir():
        return custom
    std = Path.home() / ".local" / "share" / "devconsole" / "tools"
    if std.exists():
        return std
    return None


def list_installed_versions(tools_dir: Path, tool: str) -> list[str]:
    """Verifie sur disque les versions installees de l'outil (sous-dossiers de
    `<tools>/<tool>`, hors dossiers speciaux `active`/`tmp` et caches `.*`)."""
    d = tools_dir / tool
    if not d.is_dir():
        return []
    versions: list[str] = []
    for e in d.iterdir():
        if not e.is_dir():
            continue
        name = e.name
        if name.startswith(".") or name in ("active", "tmp"):
            continue
        if parse_version(name) == (0,):
            # Dossier non-versionne (ex: gopath, npm-global, ...) : ignore,
            # on ne classifie que ce qui ressemble a une version.
            continue
        versions.append(name)
    versions.sort(key=parse_version, reverse=True)
    return versions


def active_version_on_disk(tools_dir: Path, tool: str) -> str | None:
    """Version active sur le disque : symlink `active` sinon la plus recente
    installee (replique VersionManager::get_active_version)."""
    d = tools_dir / tool
    link = d / "active"
    if link.is_symlink():
        try:
            target = link.resolve()
            return target.name
        except OSError:
            pass
    versions = list_installed_versions(tools_dir, tool)
    return versions[0] if versions else None


def warn_orphaned_replace(updates: list[Update], tools_dir: Path | None) -> None:
    """Pour chaque `replace` d'une version encore installee/active sur disque,
    avertit que cette version sort du registre : elle devient invisible/
    non-reinstallable alors que DevConsole la pointe encore. La version de
    remplacement n'existe pas forcement sur le disque."""
    if tools_dir is None:
        return
    for u in updates:
        if u.mode != "replace" or not u.old_version:
            continue
        installed = list_installed_versions(tools_dir, u.tool)
        if not installed:
            continue
        exact = [v for v in installed if v == u.old_version]
        if not exact:
            continue
        active = active_version_on_disk(tools_dir, u.tool)
        role = "ACTIVE" if active == u.old_version else "installée"
        new_installed = u.new_version in installed
        ui.blank()
        ui.warn(
            f"{u.tool} {u.old_version} {role} sur le disque ({', '.join(installed)})"
        )
        ui.detail(
            f"→ elle est RETIRÉE du registre (remplacée par {u.new_version}) et "
            f"devient invisible/inconnue dans DevConsole."
        )
        if not new_installed:
            ui.detail(
                f"→ la version {u.new_version} n'est PAS encore installée sur le disque."
            )
        ui.detail(
            f"→ action recommandée : dans DevConsole (Paramètres > versions), "
            f"installez puis activez la version {u.new_version} pour ne pas rester "
            f"sur une version orpheline."
        )
        ui.blank()


def write_versions_json(data: dict[str, Any]) -> None:
    """Ecrit versions.json puis le formate (npm run format / prettier).

    json.dumps(indent=2) ne produit pas la sortie exacte de prettier :
    sans ce passage, chaque ecriture laisse un JSON non conforme, et
    comme le hook pre-commit ne couvre pas les JSON, la salete part au
    commit. Formater ICI — apres l'ecriture, avant la copie vers
    l'embarquee — fait que les deux fichiers sont propres en un seul
    passage."""
    VERSIONS_PATH.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    try:
        proc = subprocess.run(
            ["npm", "run", "format"],
            cwd=str(ROOT),
            # stdout/consomme par --json : prettier listerait ses fichiers
            # au milieu de la sortie machine.
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError as e:
        ui.warn(
            f"Formatage prettier impossible ({e}) — lancer npm run format "
            "dans devconsole-registry avant le commit"
        )
        return
    if proc.returncode != 0:
        ui.warn(
            f"npm run format en échec (rc={proc.returncode}) — "
            f"versions.json peut rester non formaté"
        )
        if proc.stderr.strip():
            ui.detail(proc.stderr.strip())


def devconsole_repo() -> Path | None:
    """Repo DevConsole (embarquee), meme resolution que
    scripts/sync-embedded-registry.sh : $DEVCONSOLE_REPO, sinon le parent du
    registry. Les deux candidats doivent etre un depot git."""
    env = os.environ.get("DEVCONSOLE_REPO", "").strip()
    if env:
        candidate = Path(env)
    elif (ROOT.parent / ".git").is_dir():
        candidate = ROOT.parent
    else:
        return None
    return candidate if (candidate / ".git").is_dir() else None


def commit_subject(prefix: str, tools: list[str]) -> str:
    """Sujet de commit, convention du registre : « update go »,
    « update zed et drawio », « update a, b et c ». Dedoublonne en gardant
    l'ordre d'apparition (celui du rapport, celui que l'utilisateur vient de
    lire)."""
    names = list(dict.fromkeys(tools))
    if not names:
        return prefix
    if len(names) == 1:
        return f"{prefix} {names[0]}"
    return f"{prefix} " + ", ".join(names[:-1]) + f" et {names[-1]}"


def commit_paths(repo: Path, paths: list[str], message: str) -> bool:
    """Commit exactement ces chemins (retourne False s'il n'y a rien a faire).

    `git commit <chemins>` prend le contenu du DISQUE de ces seuls fichiers :
    les modifications deja indexees du depot ne partent pas avec le commit,
    contrairement a un `git add <chemin>` + `git commit` qui embarquerait
    tout l'index (et le travail en cours de l'utilisateur avec)."""
    if not (repo / ".git").is_dir():
        ui.warn(f"{repo} n'est pas un dépôt git — commit laissé à la main")
        return False
    try:
        state = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain", "--", *paths],
            capture_output=True,
            text=True,
            check=True,
        )
        if not state.stdout.strip():
            return False
        subprocess.run(
            ["git", "-C", str(repo), "commit", "--only", "-m", message, "--", *paths],
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as e:
        ui.warn(f"commit échoué dans {repo} ({e}) — committer à la main")
        return False
    ui.ok(f"Commit créé dans {repo} : {message.splitlines()[0]}")
    return True


def update_details(updates: list[Update]) -> list[str]:
    """Corps du message de commit, une ligne par mise a jour."""
    details = []
    for u in updates:
        if u.mode == "add" or not u.old_version:
            details.append(f"{u.tool} {u.new_version} (ajout)")
        else:
            details.append(f"{u.tool} {u.old_version} → {u.new_version}")
    return details


def auto_commit(
    tools: list[str],
    details: list[str],
    *,
    embedded: bool,
    prefix: str = "update",
) -> None:
    """Commit registry + embarquee avec un message genere (--commit).

    `embedded=False` pour les chemins qui n'ont pas synchronise l'embarquee
    (--add, --fill-sha) : la copie n'a pas ete refaite, donc le fichier du
    repo DevConsole n'a pas a partir avec ce message (il peut porter des
    modifications locales sans rapport)."""
    subject = commit_subject(prefix, tools)
    message = subject
    if details:
        message += "\n\n" + "\n".join(f"- {d}" for d in details)
    commit_paths(ROOT, ["versions.json"], message)
    if not embedded:
        return
    dc_repo = devconsole_repo()
    if dc_repo is None:
        ui.warn(
            "repo DevConsole introuvable — embarquée non commitée "
            "(DEVCONSOLE_REPO à définir)"
        )
        return
    commit_paths(dc_repo, [str(Path("src-tauri") / "resources" / "versions.json")], message)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write",
        action="store_true",
        help="Ecrit les mises a jour dans versions.json",
    )
    parser.add_argument(
        "--sha",
        action="store_true",
        help="Telecharge les archives pour calculer sha256 (lent)",
    )
    parser.add_argument(
        "--fill-sha",
        action="store_true",
        help="Calcule les sha256 manquants (null/vides) des entrees existantes, "
        "sans verifier les nouveautes. Combiner avec --write pour appliquer.",
    )
    parser.add_argument(
        "--tool",
        help="Outils a traiter (csv). Defaut: tous les checkers, ou tous les "
        "outils du registre avec --fill-sha",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Sortie machine (liste d'updates)",
    )
    parser.add_argument(
        "--add",
        metavar="tool@version",
        help="Ajoute une version dans versions.json (entry JSON sur stdin). "
        "Usage par scripts/update-builds.sh apres publication de la release.",
    )
    parser.add_argument(
        "--commit",
        action="store_true",
        help="Committe registry et embarquee apres ecriture, avec un message "
        "genere (« update zed et drawio »). Necessite --write ou --add.",
    )
    parser.add_argument(
        "--tools-dir",
        metavar="PATH",
        help="Chemin du tools_dir DevConsole (la ou les versions sont "
        "installees). Detecte automatiquement (portable/XDG/settings) si omis. "
        "Sert a alerter quand un 'replace' retire une version encore installee.",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Desactive les couleurs (auto sans TTY, NO_COLOR, TERM=dumb)",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Seules les mises a jour trouvees et le resume (pas les outils a jour)",
    )
    parser.add_argument(
        "--elapsed",
        action="store_true",
        help="Affiche la duree totale (par outil avec --verbose)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Affichage detaille ancien : une ligne par outil (etat, duree)",
    )
    args = parser.parse_args()
    ui.init(no_color=args.no_color, quiet=args.quiet)

    # Lancement sans argument sur un terminal interactif : ecran de questions
    # (outils / ecriture / sha256 / commit) avant le rapport — jamais en
    # pipe/CI ni quand des options sont passees en ligne de commande.
    no_args_tty = len(sys.argv) == 1 and interactive_terminal()
    q_write = q_sha = q_commit = False
    if no_args_tty:
        q_write, q_sha, q_commit = ask_action_menu(args)

    if args.commit and not (args.write or args.add):
        ui.error("--commit nécessite --write (ou --add).")
        return 2

    if args.add:
        tool, _, version = args.add.partition("@")
        if not tool or not version:
            ui.error("Usage : --add tool@version  (entry JSON sur stdin)")
            return 2
        entry = json.load(sys.stdin)
        data = json.loads(VERSIONS_PATH.read_text(encoding="utf-8"))
        data = apply_updates(data, [Update(tool, None, version, entry, "add")])
        write_versions_json(data)
        ui.ok(f"Ajouté {tool} {version} dans {VERSIONS_PATH}")
        if args.commit:
            # Pas de sync ici (c'est update-builds.sh qui le fait apres tous
            # les --add) : seule la registry est commitee.
            auto_commit([tool], [f"{tool} {version} (ajout)"], embedded=False)
        return 0

    tools = [t.strip() for t in args.tool.split(",") if t.strip()] if args.tool else []
    data = json.loads(VERSIONS_PATH.read_text(encoding="utf-8"))

    if args.fill_sha:
        # Sans --tool, couvre tous les outils du registre (pas seulement les
        # checkers : le fill s'applique aussi a mysql, wezterm, ...).
        fill_tools = tools or list(data.get("tools") or {})
        unknown = [t for t in fill_tools if t not in (data.get("tools") or {})]
        if unknown:
            ui.error(f"Outils inconnus : {', '.join(unknown)}")
            ui.note(f"Disponibles : {', '.join(data.get('tools') or {})}")
            return 2
        filled = fill_missing_shas(data, fill_tools)
        if args.write:
            if filled:
                data = sort_versions_data(data)
                write_versions_json(data)
                ui.ok(f"Écrit {VERSIONS_PATH} ({len(filled)} sha256 rempli(s))")
                if args.commit:
                    # Pas de sync sur ce chemin : seule la registry est commitee.
                    auto_commit(
                        [label.split()[0] for label in filled],
                        list(dict.fromkeys(filled)),
                        embedded=False,
                        prefix="sha256",
                    )
            else:
                ui.ok("Aucun sha256 manquant.")
        else:
            ui.note(
                f"{len(filled)} sha256 à remplir — relancer avec --write pour appliquer."
            )
        return 0

    if not tools:
        tools = list(CHECKERS)
    unknown = [t for t in tools if t not in CHECKERS]
    if unknown:
        ui.error(f"Outils inconnus : {', '.join(unknown)}")
        ui.note(f"Disponibles : {', '.join(CHECKERS)}")
        return 2

    all_updates: list[Update] = []
    n_uptodate = 0
    n_errors = 0
    error_tools: list[str] = []
    t_start = time.perf_counter()
    tool_w = max(len(t) for t in tools)

    run_modes = []
    if args.write:
        run_modes.append("--write")
    elif q_write:
        run_modes.append("--write (après sélection)")
    if args.sha:
        run_modes.append("--sha")
    elif q_sha:
        run_modes.append("--sha (après sélection)")
    if args.commit or q_commit:
        run_modes.append("--commit")
    if not run_modes:
        run_modes.append("mode rapport (aucune écriture)")
    ui.header(len(tools), run_modes)

    # Mode compact par defaut : une seule ligne dynamique (toupie + outil en
    # cours + pourcentage) reecrite en place ; les trouvailles s'impriment au
    # fil de l'eau au-dessus. --verbose retablit l'affichage detaille ancien.
    verbose = args.verbose
    prog.start(total=len(tools), elapsed=args.elapsed, enabled=not verbose)
    try:
        for i, name in enumerate(tools):
            current = (data.get("tools") or {}).get(name) or {}
            prog.step(name, i, n_found=len(all_updates))
            if verbose and not ui.quiet:
                ui.tool(name, tool_w)
            t0 = time.perf_counter()
            try:
                found = CHECKERS[name](current, args)
            except Exception as e:
                if verbose:
                    if ui.quiet:
                        ui.tool(name, tool_w)
                    ui.tool_error(f"erreur : {e}")
                else:
                    ui.finding_error(name, f"erreur : {e}")
                n_errors += 1
                error_tools.append(name)
                if verbose and args.elapsed and not ui.quiet:
                    ui.elapsed_line(time.perf_counter() - t0)
                continue
            if not found:
                n_uptodate += 1
                if verbose and not ui.quiet:
                    cur = list((current.get("versions") or {}))
                    label = max_version(cur) if cur else "?"
                    ui.uptodate(label)
            else:
                if verbose and ui.quiet:
                    ui.tool(name, tool_w)
                for upd in found:
                    if verbose:
                        ui.update(upd)
                    else:
                        ui.finding(upd, tool_w)
            if verbose and args.elapsed and not ui.quiet:
                ui.elapsed_line(time.perf_counter() - t0)
            all_updates.extend(found)
    finally:
        prog.finish()

    if not all_updates:
        counts = []
        if n_uptodate:
            counts.append(f"{ui.good(ui.OK)} {n_uptodate} à jour")
        if n_errors:
            counts.append(f"{ui.bad(ui.ERR)} {n_errors} en échec ({', '.join(error_tools)})")
        summary_lines = ["   ".join(counts)] if counts else [f"{ui.good(ui.OK)} registre à jour"]
        if n_errors:
            summary_lines.append(f"{ui.dim('→')} réessayer : --tool {','.join(error_tools)}")
        if args.elapsed:
            summary_lines.append(ui.dim(f"Durée : {fmt_duration(time.perf_counter() - t_start)}"))
        ui.summary(summary_lines)
        return 0

    if args.json:
        print(
            json.dumps(
                [
                    {
                        "tool": u.tool,
                        "old": u.old_version,
                        "new": u.new_version,
                        "mode": u.mode,
                    }
                    for u in all_updates
                ],
                indent=2,
            )
        )

    # ── sélection interactive (mode rapport sur terminal) ───────────────────
    interactive = (
        not args.write
        and not args.fill_sha
        and not args.json
        and not ui.quiet
        and interactive_terminal()
    )
    write_updates = [u for u in all_updates if u.mode != "build"]
    do_write = args.write
    commit_requested = args.commit
    chosen: list[Update] | None = None

    # Questionnaire sans argument : le choix d'ecriture est deja fait, le
    # selecteur ne sert qu'a decocher ce qu'on ne veut pas — sa validation
    # (entree) vaut confirmation finale. Avec des options (--tool, --elapsed…),
    # les questions o/n classiques restent posees apres le selecteur.
    if interactive and write_updates and (q_write or not no_args_tty):
        chosen = interactive_select(write_updates)
        if chosen is None:
            ui.note("Quitté sans rien écrire.")
        elif not chosen:
            ui.note("Aucune mise à jour sélectionnée.")
            chosen = None
        else:
            missing = sum(
                1
                for u in chosen
                for src, dst in (("url", "sha256"), ("url_windows", "sha256_windows"))
                if isinstance(u.entry.get(src), str)
                and u.entry.get(src)
                and not u.entry.get(dst)
            )
            if missing and (
                q_sha
                or (
                    not no_args_tty
                    and confirm(
                        f"Calculer les {missing} sha256 manquant(s) "
                        "(téléchargements, lent) ?",
                        default=False,
                    )
                )
            ):
                fill_update_shas(chosen)
            if q_write:
                do_write = True
                commit_requested = q_commit
            elif confirm(
                f"Écrire {len(chosen)} mise{'s' if len(chosen) > 1 else ''} à jour "
                "dans versions.json ?",
                default=True,
            ):
                do_write = True
                if confirm("Créer un commit après écriture (--commit) ?", default=False):
                    commit_requested = True
            else:
                chosen = None

    # ── avertissements (versions orphelines) sur le périmètre réel ───────────
    if interactive:
        final_updates = chosen or []
    else:
        final_updates = all_updates

    if final_updates:
        tools_dir = Path(args.tools_dir) if args.tools_dir else default_tools_dir()
        if tools_dir is None:
            ui.blank()
            ui.note(
                "(tools_dir DevConsole non détecté : contrôle des versions "
                "orphelines ignoré — passez --tools-dir pour l'activer)"
            )
        warn_orphaned_replace(final_updates, tools_dir)

    build_updates = [u for u in all_updates if u.mode == "build"]

    # ── écriture ────────────────────────────────────────────────────────────
    write_list = chosen if (interactive and chosen) else write_updates
    if do_write and write_list:
        new_data = apply_updates(data, write_list)
        write_versions_json(new_data)
        ui.ok(
            f"Écrit {VERSIONS_PATH} "
            f"({len(write_list)} mise{'s' if len(write_list) > 1 else ''} à jour)"
        )
        # Sync automatique de l'embarquée DevConsole (src-tauri/resources/
        # versions.json) — même comportement que update-builds.sh.
        sync_script = ROOT / "scripts" / "sync-embedded-registry.sh"
        synced = False
        if sync_script.is_file():
            env = dict(os.environ)
            if commit_requested:
                # --commit committe lui-même : le rappel « Committez… » du
                # sync deviendrait un doublon contredit une ligne plus bas.
                env["SYNC_COMMIT_HINT"] = "0"
            try:
                subprocess.run(
                    [str(sync_script)],
                    check=True,
                    cwd=str(ROOT),
                    env=env,
                )
                synced = True
            except subprocess.CalledProcessError as e:
                ui.warn(
                    f"Sync embarquée échouée (rc={e.returncode}) — relancer "
                    f"manuellement : scripts/sync-embedded-registry.sh"
                )
        if commit_requested:
            auto_commit(
                [u.tool for u in write_list],
                update_details(write_list),
                embedded=synced,
            )

    # ── résumé ──────────────────────────────────────────────────────────────
    counts = []
    if n_uptodate:
        counts.append(f"{ui.good(ui.OK)} {n_uptodate} à jour")
    if all_updates:
        n_maj = len(all_updates)
        counts.append(
            f"{ui.accent(ui.UP)} {n_maj} mise{'s' if n_maj > 1 else ''} à jour"
        )
    if n_errors:
        counts.append(f"{ui.bad(ui.ERR)} {n_errors} en échec")
    summary_lines = ["   ".join(counts)] if counts else [f"{ui.good(ui.OK)} registre à jour"]

    nexts: list[str] = []
    if n_errors:
        nexts.append(f"réessayer : --tool {','.join(error_tools)}")
    if build_updates:
        names = ", ".join(sorted({u.tool for u in build_updates}))
        nexts.append(f"construire {names} : scripts/update-builds.sh")
    if not do_write and write_updates:
        if no_args_tty and q_write:
            nexts.append(
                "appliquer : relancez sans argument et validez le sélecteur "
                "par Entrée"
            )
        elif no_args_tty:
            nexts.append("appliquer : relancez sans argument et cochez « write »")
        else:
            nexts.append("appliquer : relancer avec --write")
    for n in nexts:
        summary_lines.append(f"{ui.dim('→')} {n}")
    if args.elapsed:
        summary_lines.append(ui.dim(f"Durée : {fmt_duration(time.perf_counter() - t_start)}"))
    ui.summary(summary_lines)

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print(file=sys.stderr)
        ui.note("Interrompu.")
        raise SystemExit(130)

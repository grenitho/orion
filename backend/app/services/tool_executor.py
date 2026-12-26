# backend/app/services/tool_executor.py
import json
import os
import re
import shutil
import signal
import subprocess
from datetime import datetime
import sys
from app.services.semantic_search import SemanticSearchEngine

_ARTEFAK_PREFIX = (
    "dist/",
    "build/",
    "out/",
    ".next/",
    "node_modules/",
    "coverage/",
    "__pycache__/",
    ".venv/",
    "venv/",
    "target/",
    ".parcel-cache/",
)
_ARTEFAK_SUFFIX = (".map", ".pyc")


def _jalur_artefak_build(path: str) -> bool:
    """UPDATE-025 commit 24: True when a staged path is generated output
    (build dir, cache, dependency dir) rather than source. Nested dirs
    count too (frontend/dist/...), because that is exactly where the
    InvoiceFlow build churn lives."""
    p = path.replace("\\", "/")
    if p.startswith(_ARTEFAK_PREFIX) or p.endswith(_ARTEFAK_SUFFIX):
        return True
    return any(
        f"/{d}" in p for d in ("dist/", "build/", ".next/", "node_modules/", "out/")
    )


class ToolExecutor:
    # >>> PATCH ORION-27b: list of git operations forbidden through run_terminal.
    # >>> UPDATE-008 hardening: the four network/hang patterns below are
    # deliberately UNANCHORED. The old "^git ..." anchor only caught a bare
    # command, so wrapped or chained forms slipped past this list:
    #   cmd /c git push ..., powershell -Command "git push ...",
    #   cd repo && git push, sh -c 'git clone ...'
    # (those forms still hit the extension's DANGEROUS_PATTERNS approval
    # modal, but the backend rejection is the layer that must stay
    # authoritative — a modal can be clicked away, this cannot.)
    # Accepted trade-off: a harmless command that merely CONTAINS the literal
    # text e.g. "git push" (echoing it into a notes file) is rejected too;
    # the rejection message then tells the agent to leave the action to the
    # user, which is always the safe direction.
    GIT_DIBLOKIR = [
        (
            r"git\s+init\b",
            "restructures folders and is proven to hang",
            "No git repo is needed to work. Safe points are available via .orion/backups "
            "and the git_commit tool (when a repo already exists).",
        ),
        (
            r"git\s+push\b",
            "sends code to an external server without review first",
            "Ask the user to run push themselves after reviewing the changes.",
        ),
        (
            r"git\s+(pull|fetch)\b",
            "pulls remote changes that may auto-merge",
            "Ask the user to run pull/fetch themselves.",
        ),
        (
            r"git\s+clone\b",
            "downloads large repos and can hang past the timeout",
            "Ask the user to clone it themselves, then point the project at the resulting folder.",
        ),
        (
            r"git\s+reset\s+--hard|git\s+clean\s+-f|git\s+checkout\s+\.\s*$|"
            r"git\s+restore\s+\.\s*$|git\s+branch\s+-[dD]\b",
            "DISCARDS work permanently and cannot be undone",
            "To revert a single file use restore_backup; to inspect differences "
            "use git_diff. Never discard the user's work.",
        ),
        (
            r"git\s+(rebase|merge)\b",
            "rewrites commit history with a risk of conflicts",
            "Leave rebase/merge to the user.",
        ),
    ]

    def __init__(self, project_path: str = "."):
        self.project_path = os.path.abspath(project_path)
        # >>> P6.3: engine semantic search di-lazy-init saat dipakai
        self._semantic_engine = None

    def _resolve_safe_path(self, relative_path: str):
        """
        >>> FIX (path-traversal guard, defense-in-depth): main.py already has
        permission_manager.is_path_safe() for write_file/edit_file, BUT that
        only applies when the caller goes through main.py. ToolExecutor itself
        (read_file, read_file_range, read_json_path, write_file, edit_file,
        list_files) had no defense at all when called directly — a file_path
        containing '../../' could leak/overwrite files outside the project.
        Resolve to an absolute path (handling '..' and symlinks), then make
        sure the result is still inside self.project_path before touching
        anything at all.

        Return: (abs_path, None) when safe, or (None, error_message) when not.
        """
        candidate = os.path.realpath(os.path.join(self.project_path, relative_path))
        project_root = os.path.realpath(self.project_path)

        if candidate != project_root and not candidate.startswith(
            project_root + os.sep
        ):
            return None, (
                f"Error: Path '{relative_path}' resolves to a location outside the "
                f"project folder ({project_root}). Operation denied for security."
            )
        return candidate, None

    def list_files(self, path: str = ".", depth: int = 2) -> str:
        """Read the folder and file structure at a given path, dynamically."""
        target_path, err = self._resolve_safe_path(path)
        if err:
            return err
        if not os.path.exists(target_path):
            return f"Error: Path '{path}' not found."

        tree = []
        ignored_dirs = {
            ".git",
            "node_modules",
            "venv",
            ".venv",
            "__pycache__",
            ".idea",
            ".vscode",
        }

        for root, dirs, files in os.walk(target_path):
            # Filter out ignored folders
            dirs[:] = [d for d in dirs if d not in ignored_dirs]

            # Limit the depth
            # >>> FIX: root.replace(target_path, "") is fragile when target_path
            # happens to appear again as a substring elsewhere in the path
            # (e.g. a project named "app" that also has another subfolder named
            # "app"). os.path.relpath computes from the actual path structure,
            # not raw string matching.
            rel = os.path.relpath(root, target_path)
            level = 0 if rel == "." else rel.count(os.sep) + 1
            if level >= depth:
                dirs[:] = []  # Stop descending deeper
                continue

            indent = " " * 4 * level
            tree.append(f"{indent}{os.path.basename(root)}/")

            sub_indent = " " * 4 * (level + 1)
            for file in files:
                if not file.startswith("."):  # Ignore hidden files
                    tree.append(f"{sub_indent}{file}")

        return "\n".join(tree) if tree else "Empty folder."

    def read_file(self, file_path: str) -> str:
        """Read file contents with line numbers; auto-bounds large files (head + tail)
        so edits never guess line positions or whitespace."""
        full_path, err = self._resolve_safe_path(file_path)
        if err:
            return err
        try:
            with open(full_path, "r", encoding="utf-8") as f:
                content = f.read()
        except Exception as e:
            return f"Error: Cannot read file. {e!s}"

        lines = content.splitlines()
        total_lines = len(lines)
        if total_lines == 0:
            return ""

        if total_lines > 180 or len(content) > 8000:
            head_end = min(total_lines, 140)
            tail_start = max(head_end, total_lines - 40)
            head_part = [f"{i + 1}: {lines[i]}" for i in range(head_end)]
            tail_part = [f"{i + 1}: {lines[i]}" for i in range(tail_start, total_lines)]
            gap_note = (
                f"\n... [{tail_start - head_end} lines omitted: use read_file_range(file_path='{file_path}', "
                f"start_line={head_end + 1}, end_line={tail_start}) if needed] ...\n"
                if tail_start > head_end
                else "\n"
            )
            return (
                f"[BOUNDED FILE VIEW: '{file_path}' has {total_lines} lines. "
                f"Showing head (1..{head_end}) and tail ({tail_start + 1}..{total_lines}) with line numbers. "
                f"Prefer creating a NEW module/test file via write_file instead of large edits.]\n"
                + "\n".join(head_part)
                + gap_note
                + "\n".join(tail_part)
            )

        return "\n".join(f"{i + 1}: {lines[i]}" for i in range(total_lines))

    def read_file_range(
        self, file_path: str, start_line: int = 1, end_line: int = 50
    ) -> str:
        """Read a file by line range. Very useful for large files."""
        full_path, err = self._resolve_safe_path(file_path)
        if err:
            return err
        try:
            with open(full_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
        except Exception as e:
            return f"Error: Cannot read file. {e!s}"

        total_lines = len(lines)
        # Convert to 0-based indices and clamp to avoid errors
        start_idx = max(0, start_line - 1)
        end_idx = min(total_lines, end_line)

        if start_idx >= total_lines:
            return f"Error: start_line ({start_line}) exceeds the file's total lines ({total_lines})."

        result_lines = []
        for i in range(start_idx, end_idx):
            # Format: "LineNumber: LineContent"
            result_lines.append(f"{i + 1}: {lines[i].rstrip()}")

        return "\n".join(result_lines)

    def read_json_path(self, file_path: str, json_path: str) -> str:
        """Read a specific value from a JSON file using dot notation."""
        full_path, err = self._resolve_safe_path(file_path)
        if err:
            return err
        try:
            with open(full_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            return f"Error: Cannot read JSON file. {e!s}"

        keys = json_path.split(".")
        current = data
        try:
            for key in keys:
                if isinstance(current, dict):
                    current = current[key]
                elif isinstance(current, list):
                    current = current[int(key)]
                else:
                    return f"Error: Path '{json_path}' is invalid (it hits a non-dict/list data type)."
        except (KeyError, IndexError, ValueError):
            return f"Error: Path '{json_path}' not found inside the JSON."

        # Format the output so it is easy for the LLM to read
        if isinstance(current, (dict, list)):
            return json.dumps(current, indent=2)
        return str(current)

    def _backup_before_overwrite(self, full_path: str, file_path: str) -> str:
        """
        >>> FIX: write_file/edit_file used to overwrite files without any
        trace — if the LLM wrote something wrong, the old version was gone
        with no way back. Save a copy of the old file (if any) to
        .orion/backups/<path>.bak before overwriting. The backup is
        overwritten again on the next overwrite (only 1 generation back, not
        a full history) so it cannot bloat. A backup failure MUST NOT fail
        the main operation — this is an extra safety layer, not a
        precondition.
        """
        if not os.path.exists(full_path):
            return ""  # New file, nothing to back up
        try:
            backup_root = os.path.join(self.project_path, ".orion", "backups")
            backup_path = os.path.join(backup_root, file_path + ".bak")
            os.makedirs(os.path.dirname(backup_path), exist_ok=True)
            shutil.copy2(full_path, backup_path)
            return ""
        except Exception as e:
            return f" [WARNING: backup could not be created: {e}]"

    # >>> UPDATE-022 Commit 2: PER-FILE EVIDENCE ==========================
    # The InvoiceFlow M1 forensics showed a completion claim surviving
    # because nothing in the tool result tied "success" to a change ON DISK.
    # Every successful write/edit now carries an (mtime_ns, size) before ->
    # after stamp, and a write that leaves the file byte-stale comes back as
    # an explicit Error so the loop's ledger (Commit 1) records a FAILURE
    # instead of evidence. The helpers below are static/pure so the contract
    # is unit-testable without touching the filesystem twice.
    # =====================================================================

    @staticmethod
    def _stat_bukti(full_path: str):
        """(st_mtime_ns, st_size) of an existing file, else None."""
        try:
            st = os.stat(full_path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    @staticmethod
    def _bukti_string(sebelum, sesudah) -> str:
        m0 = "-" if sebelum is None else str(sebelum[0])
        s0 = "-" if sebelum is None else str(sebelum[1])
        return f"(evidence: mtime_ns {m0} -> {sesudah[0]}, size {s0} -> {sesudah[1]} bytes)"

    @staticmethod
    def _tulis_ke_disk(full_path: str, content: str) -> None:
        """The single disk-write seam (monkeypatched by the unchanged-file
        tests). UPDATE-025 commit 22 (owner Windows pytest, 2026-11-01):
        newline="" disables the text-mode translation that turned every
        LF into os.linesep on Windows - callers now hand over the EXACT
        bytes they want (edit_file re-casts into the file's own style
        first), so a file's line endings survive an edit on ANY platform."""
        with open(full_path, "w", encoding="utf-8", newline="") as f:
            f.write(content)

    @staticmethod
    def _gaya_line_ending(full_path: str) -> str:
        """UPDATE-025 commit 22: the dominant line ending currently on
        disk. edit_file reads through universal newlines (CRLF -> LF in
        memory), so without this the file's own style is forgotten before
        the write."""
        try:
            with open(full_path, "rb") as f:
                return "\r\n" if b"\r\n" in f.read() else "\n"
        except OSError:
            return "\n"

    @staticmethod
    def _baca_untuk_bukti(full_path: str):
        """Current on-disk content, or None when unreadable (coarse-mtime fallback)."""
        try:
            with open(full_path, "r", encoding="utf-8") as f:
                return f.read()
        except OSError:
            return None

    def _putusan_bukti(
        self, file_path: str, full_path: str, content_baru: str, sebelum, sesudah
    ):
        """Classify a reported-successful write against the disk.

        Returns None when the evidence is healthy (mtime moved), otherwise
        the result STRING to return instead of a Success:
          * stat unchanged but the file already holds EXACTLY the intended
            content (coarse filesystem clocks can miss a same-tick rewrite)
            -> Success with an honest 'already contained' note;
          * stat unchanged and content differs -> Error 'file unchanged'
            (the model can no longer misread a no-op as a fixed file).
        """
        if sesudah is not None and (sebelum is None or sesudah != sebelum):
            return None
        aktual = self._baca_untuk_bukti(full_path)
        # >>> UPDATE-025 commit 22: the proof read normalizes newlines while
        # content_baru may now carry the file's CRLF style; compare in the
        # same (LF) space or a healthy same-tick rewrite reads as a no-op. <<<
        if aktual is not None and aktual == content_baru.replace("\r\n", "\n"):
            return (
                f"Success: File '{file_path}' verified on disk with EXACTLY the "
                f"intended content (mtime did not move — either the file already "
                f"contained this content, or the filesystem clock granularity hid "
                f"the rewrite; the content check is the stronger evidence)."
            )
        return (
            f"Error: file unchanged on disk — '{file_path}' shows the SAME mtime/size "
            f"after the write reported success, and its content is NOT what was asked "
            f"for. Treat this edit as FAILED: re-read the file, then report honestly."
        )

    def _auto_syntax_py(self, file_path: str, full_path: str, content: str) -> str:
        """Automatic SYNTAX check after a successful .py write/edit (UPDATE-022).

        Appended to the tool-result string so a broken file is visible to the
        model AND to session_history the instant it happens — no longer only
        when someone remembers to call verify_code. Silent when the syntax is
        clean (token economy); never fails the write itself.
        """
        if not file_path.lower().endswith(".py"):
            return ""
        try:
            from app.services import code_verifier

            temuan = code_verifier.cek_sintaks_py(full_path, content)
        except Exception as e:  # noqa: BLE001 - advisory layer, never fatal
            return f"\nAUTO SYNTAX CHECK could not run: {e!s}"
        if temuan:
            return (
                "\nAUTO SYNTAX CHECK (ran immediately after this edit) — THE FILE "
                "YOU JUST WROTE IS BROKEN:\n" + temuan
            )
        return ""

    def write_file(self, file_path: str, content: str) -> str:
        """Create a new file or overwrite an existing one."""
        full_path, err = self._resolve_safe_path(file_path)
        if err:
            return err
        try:
            backup_warning = self._backup_before_overwrite(full_path, file_path)
            os.makedirs(os.path.dirname(full_path), exist_ok=True)
            sebelum = self._stat_bukti(full_path)
            self._tulis_ke_disk(full_path, content)
            sesudah = self._stat_bukti(full_path)
            vonis = self._putusan_bukti(file_path, full_path, content, sebelum, sesudah)
            if vonis is not None:
                return vonis
            sintaks = self._auto_syntax_py(file_path, full_path, content)
            self._sync_semantic_index_file(file_path)
            return (
                f"Success: File '{file_path}' written/updated.{backup_warning} "
                f"{self._bukti_string(sebelum, sesudah)}{sintaks}"
            )
        except Exception as e:
            return f"Error: Cannot write file. {e!s}"

    @staticmethod
    def _regio_terdekat(original_content: str, search_block: str) -> str:
        """UPDATE-025 commit 24: on a SEARCH miss, hand the model the file's
        CURRENT text closest to its failed block (aider-style reflection:
        the failure signal itself carries the correction). The InvoiceFlow
        transcript showed two blind retries in a row after a context
        compression: the model rebuilt its SEARCH block from stale memory
        and missed twice. Anchoring on the closest live line turns the
        retry into a copy from mechanical evidence instead of a guess.
        Returns '' when nothing is close enough to be trustworthy."""
        import difflib

        baris_file = original_content.splitlines()
        baris_cari = [b for b in search_block.splitlines() if b.strip()]
        if not baris_file or not baris_cari:
            return ""
        jangkar = baris_cari[0].strip()
        skor = []
        for i, b in enumerate(baris_file):
            r = difflib.SequenceMatcher(None, jangkar, b.strip()).ratio()
            if r >= 0.6:
                skor.append((r, i))
        if not skor:
            return ""
        skor.sort(key=lambda t: (-t[0], t[1]))
        blok = []
        for _, i in skor[:2]:
            awal = max(0, i - 2)
            akhir = min(len(baris_file), i + len(baris_cari) + 2)
            blok.append("\n".join(baris_file[awal:akhir]))
        teks = "\n---\n".join(blok)
        if len(teks) > 1500:
            teks = teks[:1500] + "\n…(truncated)"
        return (
            "\n\nCLOSEST CURRENT REGION(S) in the file RIGHT NOW (line-exact). "
            "Rebuild your SEARCH block from EXACTLY this text, or re-read the "
            "region with read_file_range first:\n---\n" + teks + "\n---"
        )

    def edit_file(self, file_path: str, diff: str):
        """
        Edit a file using the SEARCH/REPLACE format.
        """
        abs_path, err = self._resolve_safe_path(file_path)
        if err:
            return err

        if not os.path.exists(abs_path):
            return (
                f"Error: File '{file_path}' not found. Make sure the path is correct."
            )

        try:
            with open(abs_path, "r", encoding="utf-8") as f:
                original_content = f.read()
        except Exception as e:
            return f"Error reading file: {e!s}"

        # >>> UPDATE-025 commit 22: remember the on-disk style BEFORE the
        # universal-newline read hides it; the write below restores it. <<<
        gaya = self._gaya_line_ending(abs_path)

        # Regex to extract the SEARCH and REPLACE blocks
        # Expected format:
        # <<<<<<< SEARCH
        # [old code]
        # =======
        # [new code]
        # >>>>>>> REPLACE
        # >>> UPDATE-025 commit 20: the marker separators tolerate CRLF so
        # a diff authored (or relayed) with Windows endings still parses;
        # the per-block line-ending fallback below then handles the file
        # side of the same mismatch. <<<
        pattern = re.compile(
            r"<<<<<<< SEARCH\r?\n(.*?)\r?\n=======\r?\n(.*?)\r?\n>>>>>>> REPLACE",
            re.DOTALL,
        )
        matches = pattern.findall(diff)

        if not matches:
            return "Error: Invalid diff format. Make sure you use the <<<<<<< SEARCH ... ======= ... >>>>>>> REPLACE format exactly."

        new_content = original_content
        success_count = 0

        for search_block, replace_block in matches:
            # Strip trailing/leading newlines the LLM may have added unintentionally
            search_block = search_block.strip("\n")
            replace_block = replace_block.strip("\n")

            # >>> UPDATE-025 commit 20 (field transcript 2026-10-31,
            # InvoiceFlow App.jsx, 80 iterations lost): Windows sources
            # carry CRLF while model-authored SEARCH blocks carry LF, so
            # EVERY block missed on Windows projects and the model
            # confabulated around "not found" instead of editing. Match
            # the block verbatim first, then re-cast both blocks into
            # the other line-ending style; the replacement writes back
            # whichever style actually matched, so the file keeps its
            # own endings. <<<
            pasangan = None
            for _ubah in (
                lambda b: b,
                lambda b: b.replace("\r\n", "\n"),
                lambda b: b.replace("\n", "\r\n"),
            ):
                _s, _r = _ubah(search_block), _ubah(replace_block)
                if _s in new_content:
                    pasangan = (_s, _r)
                    break
            if pasangan is None:
                fails = getattr(self, "_edit_fail_counts", None)
                if fails is None:
                    fails = {}
                    setattr(self, "_edit_fail_counts", fails)
                fails[file_path] = fails.get(file_path, 0) + 1
                if file_path.lower().endswith(".md"):
                    return (
                        f"Error: SEARCH block not found in '{file_path}'. "
                        f"[MARKDOWN EDIT REDIRECT]: Do NOT guess SEARCH blocks on '{file_path}'. "
                        f"Call read_file(file_path='{file_path}') to inspect its exact text, "
                        f"then update it cleanly using write_file."
                    )
                if fails[file_path] >= 2:
                    return (
                        f"Error: SEARCH block not found in the original file. "
                        f"[HARD REDIRECT — STOP CALLING edit_file ON '{file_path}' THIS TURN]: "
                        f"edit_file failed {fails[file_path]} times on '{file_path}'. "
                        f"Do NOT retry edit_file on this file. Instead, create a NEW standalone file "
                        f"using write_file (e.g. a new service module or new test file like "
                        f"'tests/test_<feature>_extra.py') and import/run it directly."
                    )
                return (
                    f"Error: SEARCH block not found in the original file. "
                    f"There may be differing whitespace/newlines "
                    f"(the block was tried verbatim, as LF and as CRLF). "
                    f"The block may also come from a TRUNCATED read (tool "
                    f"results over 15000 chars are cut) or from stale "
                    f"memory: re-read the exact region with read_file_range "
                    f"and rebuild the block from CURRENT content before "
                    f"retrying. Do NOT rewrite the whole file to work "
                    f"around a miss. If the file exceeds ~350 lines or the user asks "
                    f"to split into smaller components, create a new focused module "
                    f"with write_file and wire a minimal import instead of large edits."
                    f"\n\nYour SEARCH block:\n---\n{search_block}\n---"
                    + self._regio_terdekat(original_content, search_block)
                )

            # Replace only the first occurrence to avoid duplicates when blocks are identical
            new_content = new_content.replace(pasangan[0], pasangan[1], 1)
            success_count += 1

        backup_warning = self._backup_before_overwrite(abs_path, file_path)
        try:
            # >>> UPDATE-022 Commit 2: before/after disk evidence around the
            # write; a stale file comes back as an explicit Error (see
            # _putusan_bukti) instead of a Success the model could misread.
            sebelum = self._stat_bukti(abs_path)
            self._tulis_ke_disk(
                abs_path,
                new_content if gaya == "\n" else new_content.replace("\n", "\r\n"),
            )
            sesudah = self._stat_bukti(abs_path)
        except Exception as e:
            return f"Error writing file: {e!s}"
        vonis = self._putusan_bukti(file_path, abs_path, new_content, sebelum, sesudah)
        if vonis is not None:
            return vonis
        if hasattr(self, "_edit_fail_counts"):
            self._edit_fail_counts.pop(file_path, None)
        sintaks = self._auto_syntax_py(file_path, abs_path, new_content)

        # The success prefix is a CONTRACT: the agent loop records evidence of
        # real work (files_changed_this_turn) and runs the post-edit
        # verification ONLY for results starting with it. Before UPDATE-004
        # this message started with "Edited file", so pure-edit turns never
        # produced evidence and the post-edit verifier never ran at all.
        self._sync_semantic_index_file(file_path)
        return (
            f"Success: edited file '{file_path}'. {success_count} block(s) replaced."
            f"{backup_warning} {self._bukti_string(sebelum, sesudah)}{sintaks}"
        )

    def search_code(self, query: str, file_pattern: str = "*") -> str:
        import fnmatch
        import os

        results = []
        max_results = 50

        BINARY_EXTENSIONS = {
            ".exe",
            ".dll",
            ".so",
            ".dylib",
            ".rlib",
            ".o",
            ".pdb",
            ".pyc",
            ".onnx",
            ".lib",
            ".obj",
            ".wav",
            ".mp3",
        }

        try:
            pattern = re.compile(re.escape(query), re.IGNORECASE)
        except re.error:
            return "Error: Invalid regex format."

        for root, dirs, files in os.walk(self.project_path):
            # Ignore folders that are not needed
            dirs[:] = [
                d
                for d in dirs
                if d
                not in {
                    ".git",
                    "node_modules",
                    "venv",
                    ".venv",
                    "__pycache__",
                    ".idea",
                    ".vscode",
                    ".orion",
                    "target",
                    "dist",
                    "build",
                }
            ]

            for file in files:
                if file_pattern != "*" and not fnmatch.fnmatch(file, file_pattern):
                    continue

                ext = os.path.splitext(file)[1].lower()
                if ext in BINARY_EXTENSIONS:
                    continue  # Skip binary files, do not read them!

                file_path = os.path.join(root, file)
                rel_path = os.path.relpath(file_path, self.project_path)

                try:
                    with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                        for line_num, line in enumerate(f, 1):
                            if pattern.search(line):
                                results.append(f"{rel_path}:{line_num}: {line.strip()}")
                                if len(results) >= max_results:
                                    return (
                                        "\n".join(results)
                                        + f"\n\n... [LIMITED: More than {max_results} results found. Sharpen your query.]"
                                    )
                except Exception:
                    continue

        if not results:
            return f"No results found for '{query}' with pattern '{file_pattern}'."
        return "\n".join(results)

    def web_search(self, query: str, max_results: int = 5) -> str:
        """Search the internet for real-time information to get unstuck."""
        try:
            from ddgs import DDGS

            with DDGS() as ddgs:
                results = [r for r in ddgs.text(query, max_results=max_results)]

            if not results:
                return "No results found for that query."

            # Format results so they are easy for the LLM to read
            formatted_results = []
            for r in results:
                formatted_results.append(
                    f"Title: {r.get('title', 'No Title')}\n"
                    f"URL: {r.get('href', 'No URL')}\n"
                    f"Snippet: {r.get('body', 'No Snippet')}"
                )
            return "\n\n---\n\n".join(formatted_results)

        except ImportError:
            return "Error: Library 'duckduckgo-search' is not installed. Run: pip install duckduckgo-search"
        except Exception as e:
            return f"Error during web search: {e!s}"

    def web_fetch(self, url: str, max_chars: int = 20000) -> str:
        """Fetch the contents of a URL and return it as clean text.

        Complements web_search: searching only yields SNIPPETS, while this
        tool lets Orion read documentation/error pages in full.

        Uses only the standard library (urllib) -- no added dependencies.
        Has SSRF protection: URLs pointing at localhost/private networks are
        REJECTED, because the destination address is chosen by the model.
        """
        import ipaddress
        import socket
        import urllib.error
        import urllib.request
        from urllib.parse import urlparse

        if not url or not isinstance(url, str):
            return "Error: Empty URL."
        url = url.strip()
        if not url.lower().startswith(("http://", "https://")):
            url = "https://" + url

        try:
            parsed = urlparse(url)
        except ValueError as e:
            return f"Error: Invalid URL: {e}"

        if parsed.hostname is None:
            return "Error: URL has no hostname."

        # ---- SSRF protection ----
        try:
            host = parsed.hostname.lower()
            if host in ("localhost", "metadata.google.internal"):
                return "Error: local/metadata URL rejected (SSRF protection)."
            infos = socket.getaddrinfo(
                host, parsed.port or (443 if parsed.scheme == "https" else 80)
            )
            for info in infos:
                ip = ipaddress.ip_address(info[4][0])
                if (
                    ip.is_private
                    or ip.is_loopback
                    or ip.is_link_local
                    or ip.is_reserved
                ):
                    return f"Error: {host} resolves to a private/loopback address ({ip}). Rejected (SSRF protection)."
        except (socket.gaierror, ValueError, OSError) as e:
            return f"Error: DNS resolution failed for {parsed.hostname}: {e}"

        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; OrionBot/1.0; code-assistant)",
                    "Accept": "text/html,application/xhtml+xml,text/plain,application/json,*/*;q=0.8",
                },
            )
            with urllib.request.urlopen(
                req, timeout=20
            ) as resp:  # nosec - URL already validated
                status = resp.status
                ctype = resp.headers.get("Content-Type", "")
                mentah = resp.read(3_000_000)  # 3 MB cap
        except urllib.error.HTTPError as e:
            return f"HTTP error {e.code} while fetching {url}: {e.reason}"
        except urllib.error.URLError as e:
            return f"Connection error while fetching {url}: {e.reason}"
        except (OSError, ValueError) as e:
            return f"Error while fetching {url}: {type(e).__name__}: {e}"

        try:
            teks = mentah.decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            return (
                f"Error: failed to decode response from {url} (Content-Type: {ctype})."
            )

        # ---- clean HTML into text ----
        if "html" in ctype.lower() or teks.lstrip()[:1].startswith("<"):
            import html as _html
            import re as _re

            # >>> P8.2: Tangkap metadata penting (<title>, og:description, JSON-LD)
            # sebelum <head> dan <script> dihapus — sangat membantu untuk halaman
            # lowongan kerja (JobPosting) & produk (Product) modern.
            meta_bagian = []
            _m_title = _re.search(r"(?is)<title[^>]*>(.*?)</title>", teks)
            if _m_title:
                _t = _html.unescape(_re.sub(r"<[^>]+>", "", _m_title.group(1))).strip()
                if _t:
                    meta_bagian.append(f"Page Title: {_t}")

            for _m_meta in _re.finditer(
                r'(?is)<meta[^>]+(?:name|property)=["\'](?:description|og:title|og:description)["\'][^>]*>',
                teks,
            ):
                _m_cnt = _re.search(r'(?is)content=["\'](.*?)["\']', _m_meta.group(0))
                if _m_cnt:
                    _val = _html.unescape(_m_cnt.group(1)).strip()
                    if _val and _val not in meta_bagian:
                        meta_bagian.append(f"Meta: {_val}")

            for _m_ld in _re.finditer(
                r'(?is)<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
                teks,
            ):
                _ld_raw = _m_ld.group(1).strip()
                if _ld_raw and any(
                    k in _ld_raw for k in ("JobPosting", "Product", "Article", "Offer")
                ):
                    meta_bagian.append(f"Structured Data (JSON-LD): {_ld_raw[:4000]}")

            # >>> PATCH ORION-35c: modern documentation pages put the navigation
            # MENU at the start of the document, so a naive extraction returns the
            # menu list instead of the content. Strip boilerplate first, then
            # prioritize <main>/<article>.
            teks = _re.sub(
                r"(?is)<(nav|header|footer|aside|menu)[^>]*>.*?</\1>", " ", teks
            )
            _inti = _re.search(r"(?is)<(main|article)[^>]*>(.*?)</\1>", teks)
            if _inti and len(_inti.group(2)) > 800:
                teks = _inti.group(2)
            teks = _re.sub(
                r"(?is)<(script|style|noscript|svg|head)[^>]*>.*?</\1>", " ", teks
            )
            teks = _re.sub(r"(?s)<!--.*?-->", " ", teks)
            teks = _re.sub(r"(?s)<[^>]+>", " ", teks)
            teks = _html.unescape(teks)
            teks = _re.sub(r"[ \t]+", " ", teks)
            teks = _re.sub(r"\n\s*\n+", "\n\n", teks).strip()

            if meta_bagian:
                header_meta = "\n".join(meta_bagian)
                teks = (
                    f"{header_meta}\n\n--- Page Body ---\n{teks}"
                    if teks
                    else header_meta
                )

        teks = teks.strip()
        if not teks:
            return f"URL {url} was fetched (HTTP {status}) but its content is empty after cleaning."

        try:
            batas = max(1000, min(int(max_chars), 100_000))
        except (TypeError, ValueError):
            batas = 20000
        terpotong = len(teks) > batas
        if terpotong:
            teks = teks[:batas]

        return (
            f"=== CONTENT OF {url} (HTTP {status}, {ctype.split(';')[0]}) ===\n"
            f"{teks}\n"
            + (
                f"\n=== [TRUNCATED at {batas} characters; the original page is longer] ==="
                if terpotong
                else "\n=== [END] ==="
            )
        )

    # >>> PATCH ORION-23a ================================================
    def _cek_sintaks_js(self, kode: str):
        """Return (line_number, message) when there is a syntax error, otherwise None.

        Uses `node --check` -- the REAL JavaScript syntax checker. Reading code
        with the model's eyes CANNOT detect a missing bracket; a parser can.
        """
        import shutil
        import subprocess
        import tempfile

        node = shutil.which("node")
        if not node:
            return (
                0,
                "node is not installed; JS syntax check skipped. "
                "Install Node.js so verify_html works fully.",
            )
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", suffix=".js", delete=False, encoding="utf-8"
            ) as f:
                f.write(kode)
                tmp = f.name
            r = subprocess.run(
                [node, "--check", tmp], capture_output=True, text=True, timeout=30
            )
            if r.returncode == 0:
                return None
            m = re.search(r"\.js:(\d+)", r.stderr)
            baris = int(m.group(1)) if m else 0
            pesan = next(
                (x.strip() for x in r.stderr.splitlines() if "Error" in x),
                r.stderr.strip()[:200],
            )
            return (baris, pesan)
        except (OSError, subprocess.SubprocessError) as e:
            return (0, f"syntax check failed to run: {e}")
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def verify_html(self, file_path: str) -> str:
        """HTML checker. Since ORION-25 this is merely an alias of verify_code;
        the checking logic lives in app/services/code_verifier.py + html_checker.py
        so there is one source of truth for all languages."""
        return self.verify_code(file_path)

    def verify_code(self, file_path: str) -> str:
        """Check ANY supported file with real parsers/compilers.

        Supports: .py .js .mjs .cjs .jsx .ts .tsx .html .htm .json .xml .svg
        .yaml .yml .css .scss -- and also FOLDERS (checks up to 40 files).

        For .py: syntax (compile), uninstalled imports (which would become
        ModuleNotFoundError at runtime), plus ruff/pyflakes when available.
        For .js: node --check. For .ts: tsc --noEmit when available.
        For .html: inline <script> syntax + duplicate ids + DOM references +
        structural tag balance.

        MUST be used before declaring code "working" or "finished".
        """
        from app.services import code_verifier

        full, err = self._resolve_safe_path(file_path)
        if err:
            return err
        return code_verifier.verify_path(full, self._pilih_interpreter_python())

    @staticmethod
    def _port_terbuka(url: str, timeout: float = 1.0) -> bool:
        import socket
        from urllib.parse import urlparse
        parsed = urlparse(url if "://" in url else f"http://{url}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    @staticmethod
    def _hentikan_proses_tree(proc) -> None:
        import os
        import signal
        import subprocess
        if proc is None or proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    timeout=10,
                )
            else:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass

    def _deteksi_port_frontend(self) -> int:
        import json
        import os
        import re
        root = self.project_path
        for rel_cfg in (
            "frontend/vite.config.ts",
            "frontend/vite.config.js",
            "frontend/vite.config.mjs",
            "vite.config.ts",
            "vite.config.js",
            "vite.config.mjs",
        ):
            full_cfg = os.path.join(root, rel_cfg.replace("/", os.sep))
            if os.path.isfile(full_cfg):
                try:
                    raw = open(full_cfg, encoding="utf-8", errors="replace").read()
                    m = re.search(r"\bport\s*:\s*(\d{2,5})", raw)
                    return int(m.group(1)) if m else 5173
                except Exception:
                    return 5173

        for rel_pkg in ("frontend/package.json", "package.json"):
            full_pkg = os.path.join(root, rel_pkg.replace("/", os.sep))
            if os.path.isfile(full_pkg):
                try:
                    data = json.loads(open(full_pkg, encoding="utf-8").read())
                    scripts = data.get("scripts") or {}
                    dev_cmd = str(scripts.get("dev") or scripts.get("start") or "")
                    m_port = re.search(r"(?:--port|-p)\s+(\d{2,5})", dev_cmd)
                    if m_port:
                        return int(m_port.group(1))
                    deps = {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}
                    if "vite" in deps or "vite" in dev_cmd:
                        return 5173
                except Exception:
                    pass
        return 3000

    def _deteksi_perintah_server(self) -> tuple[str, str]:
        import json
        import os
        root = self.project_path
        be_cmd = ""
        fe_cmd = ""

        py_exec = self._pilih_interpreter_python()
        for rel_main, app_target in (
            ("backend/app/main.py", "app.main:app"),
            ("app/main.py", "app.main:app"),
            ("main.py", "main:app"),
        ):
            full_m = os.path.join(root, rel_main.replace("/", os.sep))
            if os.path.isfile(full_m):
                be_cmd = f'"{py_exec}" -m uvicorn {app_target} --host 127.0.0.1 --port 8000'
                break

        for rel_pkg in ("frontend/package.json", "package.json"):
            full_pkg = os.path.join(root, rel_pkg.replace("/", os.sep))
            if os.path.isfile(full_pkg):
                try:
                    data = json.loads(open(full_pkg, encoding="utf-8").read())
                    scripts = data.get("scripts") or {}
                    if "dev" in scripts:
                        fe_cmd = "npm run dev"
                    elif "start" in scripts:
                        fe_cmd = "npm start"
                except Exception:
                    pass
                if fe_cmd:
                    break
        return be_cmd, fe_cmd

    def verify_e2e(
        self,
        url: str = "",
        actions: list | None = None,
        backend_cmd: str = "",
        frontend_cmd: str = "",
        startup_timeout: int = 20,
        require_actions: bool = False,
    ) -> str:
        """Run a self-contained Playwright E2E check against a live or
        ephemeral local server, intercepting console errors, uncaught page
        errors, network/CORS failures, and HTTP >= 400 API responses."""
        import os
        import subprocess
        import tempfile
        import time

        valid_actions = [
            step for step in (actions or [])
            if isinstance(step, dict) and str(step.get("action") or "").strip()
        ]
        if require_actions and not valid_actions:
            return (
                "VERDICT: FAIL — verify_e2e rejected passive GET / check because "
                "UI/API files changed or a runtime bug was reported. Provide concrete "
                "UI `actions` (e.g. click button/modal, fill inputs, submit, assert_text) "
                "so the actual user flow and API POST/PUT requests are tested."
            )

        detected_fe_port = self._deteksi_port_frontend()
        raw_url = (url or "").strip()
        if not raw_url:
            raw_url = f"http://127.0.0.1:{detected_fe_port}"
        elif raw_url in ("http://127.0.0.1:3000", "http://localhost:3000") and detected_fe_port != 3000:
            if not self._port_terbuka("http://127.0.0.1:3000"):
                raw_url = f"http://127.0.0.1:{detected_fe_port}"

        if raw_url.startswith("http://localhost"):
            target_url_probe = raw_url.replace("http://localhost", "http://127.0.0.1", 1)
        else:
            target_url_probe = raw_url

        procs = []
        log_files = []
        started_ephemeral = []
        try:
            auto_be, auto_fe = self._deteksi_perintah_server()
            be_to_run = (backend_cmd or "").strip() or auto_be
            fe_to_run = (frontend_cmd or "").strip() or auto_fe

            creation_flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            base_popen_kw = {"shell": True}
            if os.name == "nt":
                base_popen_kw["creationflags"] = creation_flags
            else:
                base_popen_kw["start_new_session"] = True

            need_be = bool(be_to_run) and not self._port_terbuka("http://127.0.0.1:8000")
            need_fe = not self._port_terbuka(target_url_probe)

            if need_be:
                be_log = tempfile.NamedTemporaryFile(mode="w+", encoding="utf-8", errors="replace", delete=False)
                log_files.append(("backend", be_log))
                be_cwd = (
                    os.path.join(self.project_path, "backend")
                    if os.path.isdir(os.path.join(self.project_path, "backend"))
                    else self.project_path
                )
                procs.append(subprocess.Popen(be_to_run, cwd=be_cwd, stdout=be_log, stderr=subprocess.STDOUT, **base_popen_kw))
                started_ephemeral.append(f"backend ({be_to_run})")

            if need_fe and fe_to_run:
                fe_log = tempfile.NamedTemporaryFile(mode="w+", encoding="utf-8", errors="replace", delete=False)
                log_files.append(("frontend", fe_log))
                fe_cwd = (
                    os.path.join(self.project_path, "frontend")
                    if os.path.isdir(os.path.join(self.project_path, "frontend"))
                    else self.project_path
                )
                procs.append(subprocess.Popen(fe_to_run, cwd=fe_cwd, stdout=fe_log, stderr=subprocess.STDOUT, **base_popen_kw))
                started_ephemeral.append(f"frontend ({fe_to_run})")

            if need_be or need_fe:
                deadline = time.time() + max(5, min(60, int(startup_timeout or 20)))
                while time.time() < deadline:
                    fe_ready = self._port_terbuka(target_url_probe, timeout=0.4)
                    be_ready = (not need_be) or self._port_terbuka("http://127.0.0.1:8000", timeout=0.4)
                    if fe_ready and be_ready:
                        break
                    time.sleep(0.5)

            def _ambil_log_boot() -> str:
                snippets = []
                for lbl, lf in log_files:
                    try:
                        lf.flush()
                        lf.seek(0)
                        isi = lf.read().strip()
                        if isi:
                            snippets.append(f"[{lbl} log]: {isi[-600:]}")
                    except Exception:
                        pass
                return ("\n" + "\n".join(snippets)) if snippets else ""

            if need_be and not self._port_terbuka("http://127.0.0.1:8000", timeout=0.8):
                return (
                    f"VERDICT: FAIL — Backend server (127.0.0.1:8000) failed to boot "
                    f"(attempted: {be_to_run}). Fix backend startup error first."
                    + _ambil_log_boot()
                )

            if not self._port_terbuka(target_url_probe, timeout=1.0):
                return (
                    f"VERDICT: FAIL — Target frontend server {target_url_probe} unreachable after waiting "
                    f"(detected port={detected_fe_port}, ephemeral attempted: {started_ephemeral or 'none'}). "
                    "Provide explicit backend_cmd / frontend_cmd or verify server port."
                    + _ambil_log_boot()
                )

            try:
                from playwright.sync_api import sync_playwright
            except Exception as exc:
                return f"VERDICT: FAIL — Playwright Python unavailable: {exc}"

            console_errors: list[str] = []
            page_errors: list[str] = []
            http_errors: list[str] = []
            api_ok: list[str] = []
            action_logs: list[str] = []

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context()
                page = context.new_page()

                page.on(
                    "console",
                    lambda msg: console_errors.append(msg.text[:300])
                    if msg.type == "error"
                    else None,
                )
                page.on("pageerror", lambda err: page_errors.append(str(err)[:300]))

                def _on_request_failed(req):
                    try:
                        failure = req.failure or "network/CORS request failed"
                        http_errors.append(f"FAILED {req.method} {req.url} ({failure})")
                    except Exception:
                        pass

                def _on_response(resp):
                    try:
                        st = resp.status
                        r_url = resp.url
                        rtype = resp.request.resource_type
                        if st >= 400:
                            http_errors.append(f"{st} {resp.request.method} {r_url}")
                        elif rtype in ("fetch", "xhr"):
                            api_ok.append(f"{st} {resp.request.method} {r_url}")
                    except Exception:
                        pass

                page.on("requestfailed", _on_request_failed)
                page.on("response", _on_response)
                page.goto(target_url_probe, wait_until="networkidle", timeout=20000)
                action_logs.append(f"goto {target_url_probe} -> title={page.title()!r}")

                for step in valid_actions:
                    act = str(step.get("action") or "").lower().strip()
                    sel = str(step.get("selector") or "")
                    val = str(step.get("value") or "")
                    if act == "fill" and sel:
                        page.fill(sel, val, timeout=8000)
                        action_logs.append(f"fill {sel}")
                    elif act == "click" and sel:
                        page.click(sel, timeout=8000)
                        page.wait_for_timeout(600)
                        action_logs.append(f"click {sel}")
                    elif act == "wait_for" and sel:
                        page.wait_for_selector(sel, timeout=10000)
                        action_logs.append(f"wait_for {sel}")
                    elif act == "reload":
                        page.reload(wait_until="networkidle", timeout=15000)
                        action_logs.append("reload")
                    elif act == "assert_text" and val:
                        body_txt = page.inner_text("body")
                        if val not in body_txt:
                            http_errors.append(f"ASSERT_TEXT_MISSING: {val!r} not found in DOM")
                        else:
                            action_logs.append(f"assert_text {val!r} OK")

                page.wait_for_timeout(500)
                browser.close()

            defects = []
            if http_errors:
                defects.append("HTTP >= 400 / Network / CORS errors:\n  - " + "\n  - ".join(http_errors[:10]))
            if page_errors:
                defects.append("Uncaught page errors:\n  - " + "\n  - ".join(page_errors[:10]))
            if console_errors:
                defects.append("Console errors:\n  - " + "\n  - ".join(console_errors[:10]))

            verdict = "VERDICT: FAIL" if defects else "VERDICT: PASS"
            lines = [
                f"{verdict} — E2E check on {target_url_probe} "
                f"(API 2xx/3xx: {len(api_ok)}, HTTP/Network errors: {len(http_errors)}, "
                f"console errors: {len(console_errors)}, page errors: {len(page_errors)})",
            ]
            if started_ephemeral:
                lines.append("Ephemeral servers started & cleaned up: " + ", ".join(started_ephemeral))
            if action_logs:
                lines.append("Steps: " + " -> ".join(action_logs))
            if api_ok:
                lines.append("Successful XHR/Fetch calls:\n  - " + "\n  - ".join(api_ok[:10]))
            if defects:
                lines.extend(defects)
            return "\n".join(lines)
        except Exception as exc:
            return f"VERDICT: FAIL — verify_e2e exception: {type(exc).__name__}: {exc}"
        finally:
            for proc in reversed(procs):
                self._hentikan_proses_tree(proc)
            for _, lf in log_files:
                try:
                    name = lf.name
                    lf.close()
                    os.unlink(name)
                except Exception:
                    pass

    # >>> END OF PATCH ORION-23a =======================================

    # >>> PATCH ORION-26a ================================================
    def _path_backup(self, file_path: str) -> str:
        """Backup location for a file, following the pattern already used by
        _backup_before_overwrite: .orion/backups/<path>.bak"""
        return os.path.join(self.project_path, ".orion", "backups", file_path + ".bak")

    def list_backups(self, file_path: str = "") -> str:
        """List the backups available for restoration."""
        root = os.path.join(self.project_path, ".orion", "backups")
        if not os.path.isdir(root):
            return "No backups exist yet in .orion/backups/."
        entri = []
        for akar, _dirs, files in os.walk(root):
            for nama in sorted(files):
                if not nama.endswith(".bak"):
                    continue
                full = os.path.join(akar, nama)
                rel = os.path.relpath(full, root)[:-4]  # strip .bak
                if file_path and not rel.replace("\\", "/").endswith(
                    file_path.replace("\\", "/")
                ):
                    continue
                try:
                    uk = os.path.getsize(full)
                    wt = datetime.fromtimestamp(os.path.getmtime(full)).strftime(
                        "%Y-%m-%d %H:%M"
                    )
                except OSError:
                    uk, wt = 0, "?"
                entri.append(f"  {rel}  ({uk} bytes, {wt})")
        if not entri:
            return (
                "No backups"
                + (f" for '{file_path}'" if file_path else "")
                + " in .orion/backups/."
            )
        return f"Available backups ({len(entri)}):\n" + "\n".join(entri[:40])

    def restore_backup(self, file_path: str) -> str:
        """Restore a file from its latest backup.

        SAFE and REVERSIBLE: the current version (possibly broken) is backed
        up first to .orion/backups/<path>.pre-restore.bak before being
        overwritten, so restoring never loses anything permanently.
        """
        full, err = self._resolve_safe_path(file_path)
        if err:
            return err
        bak = self._path_backup(file_path)
        if not os.path.isfile(bak):
            return (
                f"Error: no backup for '{file_path}'. "
                f"Run list_backups to see what is available."
            )
        try:
            if os.path.isfile(full):
                shutil.copy2(full, bak + ".pre-restore.bak")
            os.makedirs(os.path.dirname(full), exist_ok=True)
            shutil.copy2(bak, full)
            return (
                f"Success: '{file_path}' restored from backup. "
                f"The pre-restore version is kept in .orion/backups/"
                f"{file_path}.pre-restore.bak in case you need to roll back again. "
                f"Now run verify_code on that file to make sure its contents are healthy."
            )
        except OSError as e:
            return f"Error: failed to restore '{file_path}': {e}"

    def delete_file(self, file_path: str) -> str:
        """Delete a file, BUT back it up first so it can be restored.

        Orion previously could only delete via run_terminal (triggering the
        confirmation modal and leaving no way back). This is the safe path.
        """
        full, err = self._resolve_safe_path(file_path)
        if err:
            return err
        if not os.path.isfile(full):
            return f"Error: file not found: {file_path}"
        try:
            peringatan = self._backup_before_overwrite(full, file_path)
            os.remove(full)
            self._sync_semantic_index_file(file_path, deleted=True)
            return (
                f"Success: '{file_path}' deleted. Its last copy is in "
                f".orion/backups/{file_path}.bak — restore it with restore_backup "
                f"if it turns out to be needed.{peringatan}"
            )
        except OSError as e:
            return f"Error: failed to delete '{file_path}': {e}"

    def move_file(self, from_path: str, to_path: str) -> str:
        """Move/rename a file inside the project, backing up the source first."""
        src, err = self._resolve_safe_path(from_path)
        if err:
            return err
        dst, err2 = self._resolve_safe_path(to_path)
        if err2:
            return err2
        if not os.path.isfile(src):
            return f"Error: source not found: {from_path}"
        if os.path.exists(dst):
            return (
                f"Error: destination already exists: {to_path}. Delete it first with delete_file "
                f"if you really intend to overwrite, so the intent is explicit."
            )
        try:
            self._backup_before_overwrite(src, from_path)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
            self._sync_semantic_index_file(from_path, deleted=True)
            self._sync_semantic_index_file(to_path, deleted=False)
            return (
                f"Success: '{from_path}' moved to '{to_path}'. "
                f"The source backup remains in .orion/backups/{from_path}.bak. "
                f"Remember: update imports/references that point to the old path."
            )
        except OSError as e:
            return f"Error: failed to move: {e}"

    # >>> UPDATE-025 hotfix-2 (InvoiceFlow incident 2026-10-28): the
    # checkpoint tool used to be a blind `git add -A`. On a project
    # without a .gitignore it committed the ENTIRE frontend/node_modules
    # (thousands of files), frontend/dist, __pycache__ pyc files and —
    # worst — .orion/session_history.json, i.e. a copy of the owner's
    # conversation. Hygiene is now MECHANICAL (teeth in code, not a
    # prompt rule the model may forget): ensure a baseline .gitignore,
    # untrack already-tracked generated paths, then stage & commit, and
    # REPORT what happened including the staged file count so a
    # checkpoint can never again say "complete" while hiding that 99%
    # of the commit was dependencies.
    GITIGNORE_BASELINE = (
        "node_modules/",
        "dist/",
        "build/",
        "__pycache__/",
        "*.pyc",
        ".venv/",
        "venv/",
        ".orion/",
    )
    # Directory NAMES that mark generated content at ANY depth. The
    # first hotfix-2 version anchored prefixes at the repo root and
    # therefore missed exactly the InvoiceFlow case: tracked paths like
    # frontend/node_modules/... and frontend/dist/... never startswith
    # "node_modules/". .gitignore patterns are unanchored (they match
    # at any depth); the untrack matcher must be equally unanchored.
    GENERATED_DIRS = (
        "node_modules",
        "dist",
        "build",
        "__pycache__",
        ".venv",
        "venv",
        ".orion",
    )

    def _generated_top(self, jalur_rel: str):
        """The generated directory owning a tracked path, at any depth.

        Returns the path of that directory (for `git rm -r --cached`),
        the file itself for stray .pyc files, or None when the path is
        legitimate content.
        """
        parts = jalur_rel.split("/")
        for i, bagian in enumerate(parts):
            if bagian in self.GENERATED_DIRS:
                return "/".join(parts[: i + 1])
        if jalur_rel.endswith(".pyc"):
            return jalur_rel
        return None

    def _git(self, args: list, timeout: int = 120):
        return subprocess.run(
            ["git", *args],
            cwd=self.project_path,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )

    def _hygiene_gitignore(self) -> str:
        """Create or top-up the baseline .gitignore; report what changed."""
        path = os.path.join(self.project_path, ".gitignore")
        try:
            if not os.path.exists(path):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(
                        "# Baseline ignore file created automatically by "
                        "Orion's git_commit hygiene (UPDATE-025 hotfix-2).\n"
                        + "".join(f"{p}\n" for p in self.GITIGNORE_BASELINE)
                    )
                return ".gitignore created"
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                isi = f.read()
            garis = {g.strip() for g in isi.splitlines()}
            hilang = [p for p in self.GITIGNORE_BASELINE if p not in garis]
            if hilang:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(
                        "\n# Added by Orion's git_commit hygiene "
                        "(UPDATE-025 hotfix-2).\n" + "".join(f"{p}\n" for p in hilang)
                    )
                return f".gitignore topped up (+{len(hilang)} pattern)"
            return ""
        except OSError as e:
            return f".gitignore hygiene skipped ({e})"

    def _hygiene_untrack(self) -> str:
        """Untrack generated paths that earlier blind commits swallowed.

        `git rm --cached` only touches the INDEX — files stay on disk.
        The removal rides the next commit, which is exactly how the
        InvoiceFlow repo heals without history rewriting. Matches
        generated directories at ANY depth (see GENERATED_DIRS).
        """
        r = self._git(["ls-files"], timeout=60)
        if r.returncode != 0:
            return ""
        pasangan = [
            (baris, self._generated_top(baris)) for baris in r.stdout.splitlines()
        ]
        pasangan = [(b, t) for b, t in pasangan if t]
        if not pasangan:
            return ""
        top = sorted({t for _, t in pasangan})
        r2 = self._git(
            ["rm", "-r", "--cached", "--quiet", "--ignore-unmatch", "--", *top]
        )
        if r2.returncode != 0:
            return f"untrack failed ({(r2.stderr or '').strip()[:200]})"
        return f"{len(pasangan)} generated file(s) untracked (kept on disk)"

    def git_commit(self, message: str) -> str:
        """Create a safe point (checkpoint) with git commit.

        Orion used to attempt `git commit` through run_terminal -- scary for
        the user because it triggered the shell-command confirmation modal.
        This is a controlled dedicated path: no shell, and it rejects with a
        clear message when the folder is not a git repo. Since UPDATE-025
        hotfix-2 it also runs the mechanical hygiene steps (baseline
        .gitignore, untrack generated paths, staged-count report).
        """
        pesan = (message or "").strip() or "Orion checkpoint"
        if not os.path.isdir(os.path.join(self.project_path, ".git")):
            return (
                "Error: this project folder is NOT a git repo, so there is nothing to "
                "commit. If you want a safe point without git, use the backups: "
                "every write_file/edit_file already saves .orion/backups automatically."
            )
        try:
            laporan = [
                s for s in (self._hygiene_gitignore(), self._hygiene_untrack()) if s
            ]
            r = self._git(["add", "-A"])
            if r.returncode != 0:
                return f"Error git add: {r.stderr.strip()[:300]}"
            hitung = self._git(["diff", "--cached", "--name-only"], timeout=60)
            n_staged = (
                len([b for b in hitung.stdout.splitlines() if b.strip()])
                if hitung.returncode == 0
                else -1
            )
            # >>> UPDATE-025 commit 24: RITUAL-COMMIT GUARD (InvoiceFlow
            # transcript 2026-11-01). Every edit_file in the turn FAILED,
            # `npm run build` then rewrote generated output, and the
            # checkpoint commit turned that churn into "Perubahan telah
            # disimpan dalam commit 3e4433d" — a save point manufactured
            # out of build artifacts while the turn ledger held ZERO
            # source mutations. Refuse when EVERY added/modified staged
            # path is generated output. Deletions are exempt on purpose:
            # the hygiene untrack step stages exactly those (index-only
            # removals) and they must stay committable.
            am = self._git(
                ["diff", "--cached", "--name-only", "--diff-filter=AM"], timeout=60
            )
            nama_am = (
                [b.strip() for b in am.stdout.splitlines() if b.strip()]
                if am.returncode == 0
                else []
            )
            if nama_am and all(_jalur_artefak_build(p) for p in nama_am):
                contoh = ", ".join(nama_am[:5]) + ("…" if len(nama_am) > 5 else "")
                return (
                    "Error: ritual-commit guard — every added/modified staged path "
                    f"is a build artifact ({contoh}); no source file is staged. A "
                    "checkpoint here would manufacture 'saved changes' out of "
                    "generated output (npm build, caches). Edit the source first, "
                    "or ask the user explicitly to commit artifacts only."
                )
            r2 = self._git(["commit", "-m", pesan])
            keluar = (r2.stdout or r2.stderr).strip()
            if r2.returncode != 0:
                if "nothing to commit" in keluar.lower():
                    return "Nothing to commit (working tree clean)." + (
                        " Hygiene: " + "; ".join(laporan) + "." if laporan else ""
                    )
                return f"Error git commit: {keluar[:300]}"
            ringkas = f"Success: git checkpoint created. {keluar.splitlines()[0] if keluar else ''}"
            if n_staged >= 0:
                ringkas += f" Staged files in this commit: {n_staged}."
                if n_staged > 200:
                    ringkas += (
                        " LARGE COMMIT: more than 200 files — generated dirs are "
                        "already excluded by hygiene, so confirm with the user that "
                        "this bulk is intended before relying on this checkpoint."
                    )
            if laporan:
                ringkas += " Hygiene: " + "; ".join(laporan) + "."
            return ringkas
        except (OSError, subprocess.SubprocessError) as e:
            return f"Error running git: {e}"

    # >>> END OF PATCH ORION-26a ========================================

    # >>> PATCH ORION-30a ================================================
    def _pilih_interpreter_python(self) -> str:
        """Use the CHECKED PROJECT'S OWN venv, not the Orion backend's venv.

        Without this, `run_tests` on another project ran with the backend's
        interpreter: that project's dependencies were invisible, and the
        report could claim "ModuleNotFoundError" that does not actually exist
        in the project environment -- or conversely, pass only because the
        backend happened to have the package.
        """
        for kandidat in (
            os.path.join(self.project_path, ".venv", "Scripts", "python.exe"),
            os.path.join(self.project_path, "venv", "Scripts", "python.exe"),
            os.path.join(self.project_path, ".venv", "bin", "python"),
            os.path.join(self.project_path, "venv", "bin", "python"),
        ):
            if os.path.isfile(kandidat):
                return kandidat
        return sys.executable

    def _pytest_terpasang(self, interpreter: str) -> bool:
        try:
            r = subprocess.run(
                [interpreter, "-c", "import pytest"],
                capture_output=True,
                text=True,
                timeout=30,
                cwd=self.project_path,
                stdin=subprocess.DEVNULL,
            )
            return r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _deteksi_runner_test(self):
        """Decide how to run tests based on the project contents. Return (name, argv) or None."""
        root = self.project_path

        # Python: pytest
        punya_pytest_cfg = any(
            os.path.exists(os.path.join(root, n))
            for n in ("pytest.ini", "tox.ini", "setup.cfg", "conftest.py")
        )
        if punya_pytest_cfg or self._ada_file_test_python(root):
            interp = self._pilih_interpreter_python()
            if not self._pytest_terpasang(interp):
                return ("pytest-hilang", [interp])  # flagged; handled by run_tests
            return (
                "pytest",
                [interp, "-m", "pytest", "-q", "--tb=line", "-p", "no:cacheprovider"],
            )

        # Node: package.json with a test script that is not a placeholder
        pkg = os.path.join(root, "package.json")
        if os.path.isfile(pkg):
            try:
                with open(pkg, encoding="utf-8", errors="replace") as f:
                    data = json.load(f)
                skrip = (data.get("scripts") or {}).get("test", "")
                if skrip and "no test specified" not in skrip:
                    return ("npm", ["npm", "test", "--silent"])
            except (OSError, ValueError):
                pass

        # Go
        if os.path.isfile(os.path.join(root, "go.mod")):
            return ("go", ["go", "test", "./..."])

        return None

    @staticmethod
    def _ada_file_test_python(root: str) -> bool:
        for _akar, dirs, files in os.walk(root):
            dirs[:] = [
                d
                for d in dirs
                if d
                not in (
                    ".git",
                    "node_modules",
                    ".venv",
                    "venv",
                    "__pycache__",
                    "dist",
                    "build",
                    ".orion",
                )
            ]
            for nama in files:
                if nama.startswith("test_") or nama.endswith("_test.py"):
                    return True
        return False

    def run_tests(self, command: str = "", timeout: int = 180) -> str:
        """Run the project's test suite and REPORT THE RESULTS IN DETAIL.

        Why this tool exists: without it, the only way for Orion to learn the
        code's behaviour was running it via run_terminal and reading hundreds
        of lines of raw output -- token-expensive and easy to misread.
        Here the output is condensed to: pass/fail counts + the list of
        failed tests + one cause line per failure.

        The runner is detected automatically (pytest / npm test / go test)
        unless `command` is filled in manually. Running tests means running
        project code -- the same trust level as running the application.
        """
        if command and command.strip():
            nama, argv = "manual", command.strip().split()
        else:
            deteksi = self._deteksi_runner_test()
            if not deteksi:
                return (
                    "No test framework found in this project (no pytest.ini/"
                    "conftest.py/test_*.py, no test script in package.json, and no go.mod). "
                    "A project without tests cannot verify its own behavior -- "
                    "consider adding at least one test, or run "
                    "verify_code for syntax and structure checks."
                )
            nama, argv = deteksi

        if nama == "pytest-hilang":
            interp = argv[0]
            return (
                "This project HAS test files, but pytest is not installed in the project "
                f"interpreter ({interp}). This is not a code failure. Run it yourself: "
                f'"{interp}" -m pip install pytest   then call run_tests again, '
                "or ask the user for permission to install it."
            )

        try:
            batas = max(10, min(int(timeout), 600))
        except (TypeError, ValueError):
            batas = 180

        try:
            r = subprocess.run(
                argv,
                cwd=self.project_path,
                capture_output=True,
                text=True,
                timeout=batas,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return (
                f"Tests ({nama}) DID NOT FINISH within {batas} seconds. "
                "A test is likely hanging (waiting for input/network). "
                "Run it manually with a longer timeout to see which one."
            )
        except (OSError, subprocess.SubprocessError) as e:
            return f"Failed to run tests ({nama}): {e}"

        keluar = (r.stdout or "") + ("\n" + r.stderr if r.stderr else "")
        return self._urai_hasil_test(nama, r.returncode, keluar)

    def _urai_hasil_test(self, nama: str, kode_keluar: int, keluar: str) -> str:
        """Condense test output into a report that is token-cheap and easy to act on."""
        baris = keluar.splitlines()

        if nama == "pytest":
            gagal = [b.strip() for b in baris if b.strip().startswith("FAILED ")]
            error = [b.strip() for b in baris if b.strip().startswith("ERROR ")]
            ringkasan = next(
                (
                    b.strip()
                    for b in reversed(baris)
                    if re.search(r"\d+ (passed|failed|error)", b)
                ),
                "",
            )
            if kode_keluar == 0 and not gagal and not error:
                return (
                    f"ALL TESTS PASSED ({nama}). {ringkasan or 'see output'}. "
                    "The code changes are safe with respect to the existing tests."
                )
            bagian = [f"TESTS FAILED ({nama}). {ringkasan}"]
            bagian.extend(f"  {g[:160]}" for g in gagal[:15])
            bagian.extend(f"  {e[:160]}" for e in error[:10])
            sebab = [
                b.strip()
                for b in baris
                if re.match(r"^.{0,120}Error|assert", b.strip())
            ]
            if sebab:
                bagian.append("  causes (related lines):")
                bagian.extend(f"    {x[:150]}" for x in sebab[:8])
            bagian.append(
                "Fix the failures above first; do NOT report the task as complete "
                "while tests are still red."
            )
            return "\n".join(bagian)

        # other runners (npm/go/manual): condense generically
        pola_gagal = re.search(r"(\d+)\s+(?:failed|failing)", keluar, re.I)
        pola_lulus = re.search(r"(\d+)\s+(?:passed|ok\b)", keluar, re.I)
        if kode_keluar == 0:
            return (
                f"TESTS PASSED ({nama}). "
                f"passed={pola_lulus.group(1) if pola_lulus else '?'} "
                f"failed={pola_gagal.group(1) if pola_gagal else '0'}."
            )
        penting = [b.strip() for b in baris if b.strip()][-25:]
        return (
            f"TESTS FAILED ({nama}, exit {kode_keluar}). "
            f"failed={pola_gagal.group(1) if pola_gagal else '?'}.\n"
            "  last 25 lines of output:\n"
            + "\n".join(f"    {b[:160]}" for b in penting)
            + "\nFix these before claiming completion."
        )

    # >>> END OF PATCH ORION-30a ========================================

    def git_status(self) -> str:
        """View the list of changed files (very token-efficient)."""
        try:
            # Only take the names of modified, added, or deleted files
            cmd = ["git", "status", "--porcelain"]
            result = subprocess.run(
                cmd, cwd=self.project_path, capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0:
                if not result.stdout.strip():
                    return "Working tree clean. No files changed."

                # Format the output to be readable and very terse
                lines = result.stdout.strip().split("\n")
                return f"Changed files ({len(lines)} files):\n" + "\n".join(
                    [f"- {line[3:]}" for line in lines if line]
                )
            return f"Error git status: {result.stderr}"
        except Exception as e:
            return f"Failed to run git status: {e!s}"

    def git_diff(self, file_path: str = "") -> str:
        """View code changes. SAFE: when file_path is empty it only summarizes the changed files instead of showing the whole diff."""
        try:
            if file_path:
                # If a specific file is requested, show its diff (BUT CAPPED)
                cmd = ["git", "diff", file_path]
                result = subprocess.run(
                    cmd,
                    cwd=self.project_path,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if result.returncode == 0:
                    diff_text = result.stdout
                    if not diff_text.strip():
                        return f"No changes in {file_path}."
                    # 🛡️ SAFEGUARD: cap diff output at 1500 characters (~300 tokens)
                    if len(diff_text) > 1500:
                        return (
                            diff_text[:1500]
                            + "\n\n[... DIFF TRUNCATED. Use read_file_range on this file if you need the details ...]"
                        )
                    return diff_text
                return f"Error git diff: {result.stderr}"
            else:
                # 🛡️ MAIN SAFEGUARD: when there is no file_path, do NOT show the whole project diff!
                # Just call git_status so the model knows which files changed.
                return (
                    self.git_status()
                    + "\n\n[INFO: To see the actual changes, call git_diff with a specific file_path argument, or use read_file_range.]"
                )
        except Exception as e:
            return f"Failed to run git diff: {e!s}"

    def _validasi_sandbox(self, command: str) -> tuple[bool, str]:
        """
        Memblokir perintah terminal yang berupaya keluar dari folder proyek
        atau menyentuh jalur sensitif di luar sandbox.
        """
        cmd_norm = command.strip().replace("\\", "/")
        cmd_lower = cmd_norm.lower()
        proj_norm = os.path.realpath(str(self.project_path)).replace("\\", "/").lower()

        # 1. Blokir perpindahan direktori eksplisit ke induk (..), root (/), home (~), atau drive lain
        cd_matches = re.finditer(
            r"(?:^|[;&|]\s*)(?:cd|pushd)\s+(?:/d\s+)?[\"']?([^\"';&|\n]+)",
            cmd_lower,
        )
        for match in cd_matches:
            target = match.group(1).strip()
            if (
                target.startswith("..")
                or "/.." in target
                or target.startswith("/")
                or target.startswith("~")
                or re.match(r"^[a-z]:/", target)
            ):
                if not target.startswith(proj_norm):
                    return (
                        False,
                        "[SANDBOX BLOCK] Perintah diblokir: Orion tidak diizinkan keluar dari folder proyek.",
                    )

        # 2. Blokir upaya baca/tulis/hapus menggunakan traversal relatif bertingkat (../../)
        if re.search(r"(?:^|[\s\"'=])\.\./\.\.", cmd_lower):
            return (
                False,
                "[SANDBOX BLOCK] Perintah diblokir: Terdeteksi traversal direktori keluar proyek (../..).",
            )

        return True, ""

    def run_terminal(self, command: str, timeout: int = 120) -> str:
        # >>> P4: Sandbox Guard
        aman, alasan = self._validasi_sandbox(command)
        if not aman:
            return alasan
        """
        Run a terminal command with a timeout and aggressive process-tree kill.
        Prevents zombie processes (like rustc.exe) from blocking the system.
        """
        # >>> PATCH ORION-27 ==============================================
        # Block destructive / networked / hang-prone git operations through
        # run_terminal. Real case: Orion ran `git init` through here and hung,
        # then the backend died and the user saw "connection lost". The safe
        # git operations already have their own tools (git_status, git_diff,
        # git_commit); the rest is the user's right to run consciously, not
        # the agent's.
        # ==================================================================
        for pola, alasan, saran in self.GIT_DIBLOKIR:
            if re.search(pola, command.strip().lower()):
                return (
                    f"[REJECTED BY SYSTEM] Command '{command.strip()[:70]}' may not "
                    f"be run through run_terminal because it {alasan}. {saran} "
                    "Do NOT try to work around this rejection with other command variants; "
                    "report to the user that the operation requires manual action."
                )
        # >>> FIX (fatal crash on non-Windows): subprocess.CREATE_NEW_PROCESS_GROUP
        # only EXISTS as a module attribute on Windows. On Linux/Mac,
        # `subprocess.CREATE_NEW_PROCESS_GROUP` raised AttributeError before any
        # command could run — the entire run_terminal feature was dead.
        # The solution differs per platform: Windows uses that creationflag (then
        # taskkill /T for the kill tree), POSIX uses preexec_fn=os.setsid to
        # create a new process group (then os.killpg for the kill tree).
        is_windows = sys.platform == "win32"
        popen_kwargs = {}
        if is_windows:
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["preexec_fn"] = os.setsid

        process = None
        try:
            process = subprocess.Popen(
                command,
                shell=True,
                cwd=self.project_path,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,  # Merge stderr into stdout to prevent deadlock
                stdin=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                encoding="utf-8",
                errors="replace",
                **popen_kwargs,
            )

            # Use communicate with a timeout to handle blocking safely
            output = ""
            try:
                output, _ = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                # AGGRESSIVELY KILL THE PROCESS TREE (cross-platform)
                if process and process.pid:
                    if is_windows:
                        subprocess.run(
                            f"taskkill /F /T /PID {process.pid}",
                            shell=True,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    else:
                        try:
                            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                return (
                    f"{output if output else ''}\n\n"
                    f"⏰ [SYSTEM TIMEOUT]: Command cancelled after {timeout} seconds. "
                    f"The process and all child processes (e.g. rustc.exe) were force-stopped. "
                    f"If this is a heavy build (such as a Tauri Release), run it manually in your own terminal."
                )

            # >>> CRITICAL FIX: provide a clear error message <<<
            if process.returncode != 0:
                error_msg = (
                    output.strip()
                    if output
                    else f"Process exited with code {process.returncode}"
                )
                return (
                    f"❌ [ERROR EXECUTION]: Command failed with exit code {process.returncode}\n\n"
                    f"--- Output/Error Log ---\n{error_msg}\n"
                    f"--- End of Log ---\n\n"
                    f"[SYSTEM HINT]: Analyze the error above. If this is a dependency issue, "
                    f"try installing the required packages. If it is a syntax error, fix the code."
                )

            if output.strip():
                return output.strip()
            # >>> UPDATE-025 commit 20: "Success, no output." read like a
            # healthy result and fed the 80-iteration confabulation loop
            # of 2026-10-31 ("wait, print produced nothing?"). Exit 0 with
            # an EMPTY stdout on Windows usually means the shell ate
            # nested quotes (python -c "..." under PowerShell), so name
            # that suspect and push the model toward a script file. <<<
            return (
                "Success: exit code 0 but stdout was EMPTY. If you expected "
                "output, the shell probably mangled nested quotes in your "
                "command (classic on Windows PowerShell with python -c "
                '"..."); write a small script file and run THAT instead, '
                "or fix the quoting, then retry."
            )

        except Exception as e:
            # Fallback kill for any other error (cross-platform)
            if process and process.pid:
                try:
                    if is_windows:
                        subprocess.run(
                            f"taskkill /F /T /PID {process.pid}",
                            shell=True,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    else:
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                except Exception:
                    pass
            return f"❌ [SYSTEM ERROR]: Failed to run the terminal command. {e!s}"

    # >>> P5: GitHub Integration
    def github_repo_info(self) -> str:
        from app.services import github_manager

        return github_manager.get_repo_info(self.project_path)

    def github_list_issues(self, limit: int = 5) -> str:
        from app.services import github_manager

        return github_manager.list_issues(self.project_path, limit)

    def github_create_pr(self, title: str, body: str, base_branch: str = "main") -> str:
        from app.services import github_manager

        return github_manager.create_pr(self.project_path, title, body, base_branch)

    # >>> P6.3: semantic search tools ====================================
    def _get_semantic_engine(self) -> SemanticSearchEngine:
        """Lazy-init semantic search engine untuk project ini."""
        if self._semantic_engine is None:
            self._semantic_engine = SemanticSearchEngine(
                project_path=self.project_path,
            )
        return self._semantic_engine

    def _sync_semantic_index_file(self, file_path: str, deleted: bool = False) -> None:
        """Update atau hapus entri file di semantic index secara diam-diam."""
        try:
            engine = self._get_semantic_engine()
            if not engine.index_path.exists():
                return
            if deleted and hasattr(engine, "remove_file"):
                engine.remove_file(file_path)
            elif hasattr(engine, "index_file"):
                engine.index_file(file_path)
        except Exception as e:  # noqa: BLE001 - non-fatal incremental sync
            import logging

            logging.getLogger(__name__).debug(
                "[SEMANTIC SYNC] gagal sinkronisasi %s (deleted=%s): %s",
                file_path,
                deleted,
                e,
            )

    def semantic_search(self, query: str, top_k: int = 5) -> str:
        """Cari kode berdasarkan makna. Wrapper tipis ke SemanticSearchEngine."""
        try:
            engine = self._get_semantic_engine()
            top_k = max(1, min(int(top_k or 5), 15))
            return engine.search(query, top_k=top_k)
        except Exception as e:  # noqa: BLE001 - failure contract
            return f"[SEMANTIC_SEARCH ERROR] {type(e).__name__}: {e}"

    def index_semantic_search(self) -> str:
        """Bangun index semantik proyek. Wrapper tipis ke SemanticSearchEngine."""
        try:
            engine = self._get_semantic_engine()
            return engine.index_project()
        except Exception as e:  # noqa: BLE001 - failure contract
            return f"[SEMANTIC_SEARCH ERROR] {type(e).__name__}: {e}"

    # >>> END P6.3 semantic search tools ================================

"""Unit tests for consolidated Colab/RVC cache helpers, table-driven dispatcher, and refactors."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib.util
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str, rel_path: str):
    if name in sys.modules:
        return sys.modules[name]
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_colab_jobs_pkg():
    if "colab_jobs" in sys.modules:
        return sys.modules["colab_jobs"]
    pkg_dir = REPO_ROOT / "scripts" / "colab_jobs"
    spec = importlib.util.spec_from_file_location(
        "colab_jobs",
        pkg_dir / "__init__.py",
        submodule_search_locations=[str(pkg_dir)],
    )
    assert spec is not None and spec.loader is not None
    pkg = importlib.util.module_from_spec(spec)
    sys.modules["colab_jobs"] = pkg
    spec.loader.exec_module(pkg)
    return pkg


colab_remote = _load_script("colab_remote_rvc", "scripts/colab_remote_rvc.py")
colab_rvc = _load_script("colab_rvc", "scripts/colab_rvc.py")
colab_jobs = _load_colab_jobs_pkg()


def test_colab_remote_rvc_is_self_contained_stdlib_only() -> None:
    """scripts/colab_remote_rvc.py is uploaded standalone to Colab VMs and must stay stdlib-only."""
    src_path = REPO_ROOT / "scripts" / "colab_remote_rvc.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    stdlib = set(sys.stdlib_module_names)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in stdlib, f"Non-stdlib import in colab_remote_rvc.py: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"Relative import forbidden in colab_remote_rvc.py: {node}"
            if node.module:
                top = node.module.split(".")[0]
                assert top in stdlib, f"Non-stdlib import in colab_remote_rvc.py: {node.module}"


def test_unified_cache_collectors_and_security_helpers(tmp_path: Path) -> None:
    # 1) _collect_weight_entries filters hidden files, symlinks, and disallowed extensions
    sep_dir = tmp_path / "sep"
    sep_dir.mkdir()
    (sep_dir / "model.ckpt").write_bytes(b"ok")
    (sep_dir / ".hidden.ckpt").write_bytes(b"skip")
    (sep_dir / "notes.txt").write_text("skip", encoding="utf-8")
    (sep_dir / "link.ckpt").symlink_to(sep_dir / "model.ckpt")

    weight_entries = colab_remote._collect_weight_entries(sep_dir, "sep_models")
    assert [arc for _, arc in weight_entries] == ["sep_models/model.ckpt"]

    # 2) _collect_hf_cache_entries skips locks/tmp/abs/escaping links and keeps safe rel links
    hf_dir = tmp_path / "hf"
    blobs = hf_dir / "models--x" / "blobs"
    snaps = hf_dir / "models--x" / "snapshots" / "rev1"
    locks = hf_dir / ".locks"
    blobs.mkdir(parents=True)
    snaps.mkdir(parents=True)
    locks.mkdir(parents=True)
    (blobs / "blob1").write_bytes(b"weights")
    (locks / "l1").write_bytes(b"lock")
    (snaps / "part.incomplete").write_bytes(b"partial")
    (snaps / "good.pt").symlink_to("../../blobs/blob1")
    (snaps / "abs.pt").symlink_to("/etc/passwd")
    (snaps / "escape.pt").symlink_to("../../../../outside")

    hf_entries = colab_remote._collect_hf_cache_entries(hf_dir)
    hf_arcs = [arc for _, arc in hf_entries]
    assert "svc_hf_cache/models--x/blobs/blob1" in hf_arcs
    assert "svc_hf_cache/models--x/snapshots/rev1/good.pt" in hf_arcs
    assert not any(
        "locks" in a or "incomplete" in a or "abs" in a or "escape" in a for a in hf_arcs
    )

    # 3) _verify_archive_sha256 required vs optional & mismatch handling
    arc = tmp_path / "sample.tar"
    arc.write_bytes(b"archive-bytes")
    sha = hashlib.sha256(b"archive-bytes").hexdigest()
    assert (
        colab_remote._verify_archive_sha256(
            arc, "", required=False, missing_label="A", mismatch_error="bad_sha"
        )
        == sha
    )
    with pytest.raises(ValueError, match="bad_sha"):
        colab_remote._verify_archive_sha256(
            arc, "", required=True, missing_label="A", mismatch_error="bad_sha"
        )
    with pytest.raises(FileNotFoundError):
        colab_remote._verify_archive_sha256(
            tmp_path / "missing.tar", sha, required=True, missing_label="A", mismatch_error="bad"
        )

    # 4) _normalize_archive_member_parts & _is_safe_archive_symlink
    allowed = frozenset({"rvc-venv", "sep-venv"})
    assert colab_remote._normalize_archive_member_parts("./rvc-venv/bin/python", allowed, "a") == (
        "rvc-venv",
        "bin",
        "python",
    )
    for bad_path in ("", "/etc/passwd", "rvc-venv\\evil", "rvc-venv/../escape", "other/file"):
        with pytest.raises(ValueError, match="Disallowed path"):
            colab_remote._normalize_archive_member_parts(bad_path, allowed, "a")

    stage = tmp_path / "stage"
    assert colab_remote._is_safe_archive_symlink(
        ("rvc-venv", "bin", "python"), "/usr/bin/python3.12", stage, allow_abs_venv_python=True
    )
    assert not colab_remote._is_safe_archive_symlink(
        ("rvc-venv", "bin", "python"), "/usr/bin/python3.12", stage, allow_abs_venv_python=False
    )
    assert not colab_remote._is_safe_archive_symlink(
        ("rvc-venv", "lib", "python"), "/usr/bin/python3.12", stage, allow_abs_venv_python=True
    )


def test_unified_drive_cache_restore_and_writeback_all_three_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) _resolve_drive_cache_entry error paths + manifest lookup hit
    assert colab_remote._resolve_drive_cache_entry(
        drive_token="tok",
        cache_folder_id="",
        cache_key="k1",
        expected_kind="weights",
    ) == ("", "", "", "cache_folder_unconfigured")

    monkeypatch.setattr(colab_remote, "_drive_find_file_in_folder", lambda *_a: None)
    assert colab_remote._resolve_drive_cache_entry(
        drive_token="tok",
        cache_folder_id="folder1",
        cache_key="k1",
        expected_kind="weights",
    ) == ("", "", "", "cache_miss")

    monkeypatch.setattr(
        colab_remote, "_drive_find_file_in_folder", lambda *_a: {"id": "man1", "name": "m.json"}
    )
    monkeypatch.setattr(
        colab_remote,
        "_drive_download_json",
        lambda *_a: {"version_key": "wrong", "kind": "weights"},
    )
    assert colab_remote._resolve_drive_cache_entry(
        drive_token="tok",
        cache_folder_id="folder1",
        cache_key="k1",
        expected_kind="weights",
    ) == ("", "", "", "version_mismatch")

    monkeypatch.setattr(
        colab_remote,
        "_drive_download_json",
        lambda *_a: {"version_key": "k1", "kind": "venv"},
    )
    assert colab_remote._resolve_drive_cache_entry(
        drive_token="tok",
        cache_folder_id="folder1",
        cache_key="k1",
        expected_kind="weights",
    ) == ("", "", "", "kind_mismatch")

    valid_sha = "a" * 64
    monkeypatch.setattr(
        colab_remote,
        "_drive_download_json",
        lambda *_a: {
            "version_key": "vkey",
            "kind": "venv",
            "fingerprint": "fp_other",
            "archive_file_id": "arc1",
            "sha256": valid_sha,
        },
    )
    assert colab_remote._resolve_drive_cache_entry(
        drive_token="tok",
        cache_folder_id="folder1",
        cache_key="vkey",
        expected_kind="venv",
        actual_fingerprint="fp_ok",
    ) == ("", "", "", "fingerprint_mismatch")

    # 2) _writeback_drive_cache across all 3 cache types verifies atomic order & manifest schema
    sep_dir = tmp_path / "sep"
    sep_dir.mkdir()
    (sep_dir / "bs.ckpt").write_bytes(b"BS")
    hf_dir = tmp_path / "hf"
    (hf_dir / "m").mkdir(parents=True)
    (hf_dir / "m" / "svc.pt").write_bytes(b"SVC")
    applio_dir = tmp_path / "Applio"
    (applio_dir / "rvc" / "models").mkdir(parents=True)
    (applio_dir / "rvc" / "models" / "rmvpe.pt").write_bytes(b"RMVPE")
    rvc_venv = tmp_path / "rvc-venv"
    sep_venv = tmp_path / "sep-venv"
    for v in (rvc_venv, sep_venv):
        (v / "bin").mkdir(parents=True)
        (v / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")

    uploads: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_upload_path(tok, folder, local_path, drive_name, mime, **kw):
        del tok, folder, kw
        parsed_json = (
            json.loads(local_path.read_text(encoding="utf-8"))
            if mime == "application/json"
            else None
        )
        uploads.append((drive_name, mime, parsed_json))
        return {"file_id": f"id_{len(uploads)}", "name": drive_name, "size": 10}

    monkeypatch.setattr(colab_remote, "_drive_upload_from_path", fake_upload_path)
    work_dir = tmp_path / "work"

    assert colab_remote._writeback_drive_cache(
        "svc_weights",
        drive_token="tok",
        cache_folder_id="cf1",
        cache_key="svc_weights_1234",
        work_dir=work_dir,
        sep_models_dir=sep_dir,
        svc_hf_cache=hf_dir,
    )
    assert uploads[0][0] == "svc_weights_1234.tar.zst"
    assert uploads[1][0] == "svc_weights_1234.manifest.json"
    assert uploads[1][2] is not None
    assert uploads[1][2]["svc_model_files"] == 1
    assert uploads[1][2]["sep_model_files"] == 1

    uploads.clear()
    assert colab_remote._writeback_drive_cache(
        "rvc_weights",
        drive_token="tok",
        cache_folder_id="cf1",
        cache_key="weights_cover_abcd",
        work_dir=work_dir,
        applio_dir=applio_dir,
        sep_models_dir=sep_dir,
    )
    assert uploads[0][0].startswith("weights_cover_abcd_") and uploads[0][0].endswith(".tar")
    assert uploads[1][0] == "weights_cover_abcd.manifest.json"
    assert uploads[1][2] is not None
    assert uploads[1][2]["applio_model_files"] == 1

    uploads.clear()
    assert colab_remote._writeback_drive_cache(
        "venv",
        drive_token="tok",
        cache_folder_id="cf1",
        cache_key="venv_fp_1234",
        work_dir=work_dir,
        rvc_venv=rvc_venv,
        sep_venv=sep_venv,
        fingerprint="ubuntu22.04_x86_64_py3.12_cuda12.4",
    )
    assert uploads[0][0].startswith("venv_fp_1234_") and uploads[0][0].endswith(".tar.gz")
    assert uploads[1][0] == "venv_fp_1234.manifest.json"
    assert uploads[1][2] is not None
    assert uploads[1][2]["fingerprint"] == "ubuntu22.04_x86_64_py3.12_cuda12.4"

    # Unknown fingerprint rejected without uploading; unknown cache_type raises ValueError
    assert not colab_remote._writeback_drive_cache(
        "venv",
        drive_token="tok",
        cache_folder_id="cf1",
        cache_key="venv_bad",
        work_dir=work_dir,
        fingerprint="ubuntu_unknown",
    )
    with pytest.raises(ValueError, match="Unsupported cache_type"):
        colab_remote._writeback_drive_cache(
            "invalid_kind",
            drive_token="tok",
            cache_folder_id="cf1",
            cache_key="k",
            work_dir=work_dir,
        )

    # 3) _restore_drive_cache rejects unknown fingerprint for venv
    assert colab_remote._restore_drive_cache(
        "venv",
        drive_token="tok",
        cache_folder_id="cf1",
        cache_key="venv_x",
        work_dir=work_dir,
        actual_fingerprint="linux_unknown",
    ) == (False, "fingerprint_unknown", {})


def test_table_driven_env_and_cli_dispatchers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_actions = {"reassemble", "split", "setup", "train", "cover"}
    assert set(colab_remote._ENV_ACTION_HANDLERS) == expected_actions
    assert set(colab_remote._CLI_ACTION_HANDLERS) == expected_actions

    with pytest.raises(ValueError, match="Unsupported HAKIMI_COLAB_ACTION"):
        colab_remote._dispatch_env_inner("unknown_action", "")

    # 1) CLI dispatch via main(argv=...) hits table handlers and prints STATUS OK
    calls: list[tuple[str, Any]] = []
    monkeypatch.setattr(
        colab_remote,
        "split_file",
        lambda i, d, chunk_mb=6: calls.append(("split", (i, d, chunk_mb))),
    )
    monkeypatch.setattr(
        colab_remote,
        "reassemble_chunks",
        lambda d, o, sha="", remove_chunks=True: calls.append(
            ("reasm", (d, o, sha, remove_chunks))
        ),
    )
    monkeypatch.setattr(
        colab_remote,
        "action_setup",
        lambda **kw: calls.append(("setup", kw)) or {"setup_mode": kw.get("mode", "all")},
    )
    monkeypatch.setattr(
        colab_remote,
        "action_train",
        lambda **kw: (calls.append(("train", kw)), (tmp_path / "m.pth", tmp_path / "m.index"))[1],
    )
    monkeypatch.setattr(
        colab_remote,
        "action_cover",
        lambda **kw: calls.append(("cover", kw)) or {"engine_requested": "dual", "candidates": []},
    )

    out_buf = io.StringIO()
    with contextlib.redirect_stdout(out_buf):
        assert colab_remote.main(["split", "--input", "a.bin", "--chunk-dir", "cdir"]) == 0
        assert (
            colab_remote.main(
                ["reassemble", "--chunk-dir", "cdir", "--output", "o.bin", "--keep-chunks"]
            )
            == 0
        )
        assert colab_remote.main(["setup", "--mode", "svc"]) == 0
        assert colab_remote.main(["train", "--epochs", "40"]) == 0
        assert colab_remote.main(["cover", "--source", "s.mp3", "--engine", "dual"]) == 0
    assert [c[0] for c in calls] == ["split", "reasm", "setup", "train", "cover"]
    assert calls[1][1][3] is False  # --keep-chunks -> remove_chunks=False
    assert calls[2][1]["mode"] == "svc"
    assert calls[3][1]["epochs"] == 40
    assert out_buf.getvalue().count(f"{colab_remote.STATUS_PREFIX}OK") == 5

    # 2) Env dispatch for train direct Drive upload emits DRIVE_OUTPUTS_PREFIX
    pth_f = tmp_path / "m.pth"
    idx_f = tmp_path / "m.index"
    pth_f.write_bytes(b"PTH-DATA")
    idx_f.write_bytes(b"IDX-DATA")
    monkeypatch.setenv("HAKIMI_DRIVE_MODELS_FOLDER_ID", "folder_models_1")
    monkeypatch.setattr(
        colab_remote,
        "_drive_upload_from_path",
        lambda _t, _f, lp, name, _m, **_kw: {"file_id": f"drv_{name}", "name": name, "size": 8},
    )
    train_buf = io.StringIO()
    with contextlib.redirect_stdout(train_buf):
        colab_remote._dispatch_env("train", drive_token="ya29.tok_train")
    assert colab_remote.DRIVE_OUTPUTS_PREFIX in train_buf.getvalue()
    line = next(
        ln
        for ln in train_buf.getvalue().splitlines()
        if ln.startswith(colab_remote.DRIVE_OUTPUTS_PREFIX)
    )
    payload = json.loads(line[len(colab_remote.DRIVE_OUTPUTS_PREFIX) :])
    assert payload["pth"]["file_id"] == "drv_m.pth"
    assert payload["index"]["file_id"] == "drv_m.index"
    monkeypatch.delenv("HAKIMI_DRIVE_MODELS_FOLDER_ID", raising=False)


def test_env_cover_direct_upload_fallback_chunks_and_post_writeback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "out"
    chunks_dir = tmp_path / "chunks"
    out_dir.mkdir()
    (out_dir / "cover_full.mp3").write_bytes(b"ID3-full-main")
    (out_dir / "cover_chorus.mp3").write_bytes(b"ID3-chorus-main")
    (out_dir / "cover_yingmusic_svc_full.mp3").write_bytes(b"ID3-ying-full")
    (out_dir / "cover_yingmusic_svc_chorus.mp3").write_bytes(b"ID3-ying-chorus")

    monkeypatch.setattr(colab_remote, "DEFAULT_OUT_DIR", out_dir)
    monkeypatch.setattr(colab_remote, "DEFAULT_CHUNKS_DIR", chunks_dir)
    monkeypatch.setattr(colab_remote, "DEFAULT_WORK_DIR", tmp_path / "work")
    monkeypatch.setattr(colab_remote, "DEFAULT_SEP_MODELS_DIR", tmp_path / "sep")
    monkeypatch.setattr(colab_remote, "DEFAULT_SVC_HF_CACHE", tmp_path / "hf")
    (tmp_path / "sep").mkdir()
    (tmp_path / "sep" / "model.ckpt").write_bytes(b"BS")

    sample_meta = {
        "engine_requested": "dual",
        "engine_used": "yingmusic_svc",
        "chorus_duration_sec": 45.0,
        "candidates": [
            {
                "key": "yingmusic_svc",
                "engine": "yingmusic_svc",
                "status": "succeeded",
                "duration_ms": 45000,
                "local_chorus_file": "cover_yingmusic_svc_chorus.mp3",
                "local_full_file": "cover_yingmusic_svc_full.mp3",
            },
            {
                "key": "seed_vc",
                "engine": "seed_vc",
                "status": "failed",
                "error_code": "seed_vc_failed",
                "error": "oom",
            },
        ],
    }

    # 1) Direct Drive upload failure lazily triggers _generate_cover_fallback_chunks
    monkeypatch.setattr(colab_remote, "action_cover", lambda **_kw: dict(sample_meta))
    monkeypatch.setattr(
        colab_remote,
        "_drive_upload_from_path",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("drive 503")),
    )
    monkeypatch.setenv("HAKIMI_DRIVE_SONGS_FOLDER_ID", "songs_f1")
    monkeypatch.setenv("HAKIMI_COVER_PREFIX", "test_song")
    colab_remote._dispatch_env("cover", drive_token="ya29.tok_cover")
    assert (chunks_dir / "cover_chorus" / "manifest.json").is_file()
    assert (chunks_dir / "cover_yingmusic_svc_chorus" / "manifest.json").is_file()

    # 2) Direct Drive input download error emits DRIVE_DIRECT_ERROR_PREFIX and raises
    monkeypatch.setenv("HAKIMI_DRIVE_SOURCE_FILE_ID", "src_bad_1")
    monkeypatch.setattr(
        colab_remote,
        "_drive_download_to_path",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("network drop")),
    )
    err_buf = io.StringIO()
    with contextlib.redirect_stdout(err_buf):
        with pytest.raises(RuntimeError, match="drive_direct_input_failed:source:RuntimeError"):
            colab_remote._dispatch_env("cover", drive_token="ya29.tok_cover")
    assert colab_remote.DRIVE_DIRECT_ERROR_PREFIX in err_buf.getvalue()
    monkeypatch.delenv("HAKIMI_DRIVE_SOURCE_FILE_ID", raising=False)

    # 3) Post-cover SVC weight writeback emits CACHE_STATUS_PREFIX
    writeback_calls: list[str] = []
    monkeypatch.setattr(
        colab_remote,
        "_drive_upload_from_path",
        lambda _t, _f, _p, name, _m, **_kw: {"file_id": f"drv_{name}", "name": name, "size": 12},
    )
    monkeypatch.setattr(
        colab_remote,
        "_writeback_drive_cache",
        lambda cache_type, **_kw: writeback_calls.append(cache_type) or True,
    )
    monkeypatch.setenv("HAKIMI_CACHE_FOLDER_ID", "cache_f1")
    monkeypatch.setenv("HAKIMI_CACHE_WRITEBACK", "1")
    monkeypatch.setenv("HAKIMI_CACHE_WEIGHTS_WRITEBACK_AFTER_COVER", "1")
    ok_buf = io.StringIO()
    with contextlib.redirect_stdout(ok_buf):
        colab_remote._dispatch_env("cover", drive_token="ya29.tok_cover")
    assert writeback_calls == ["svc_weights"]
    assert colab_remote.DRIVE_OUTPUTS_PREFIX in ok_buf.getvalue()
    assert colab_remote.CACHE_STATUS_PREFIX in ok_buf.getvalue()


def test_colab_rvc_cli_trimmed_and_pipeline_helpers_behavior(tmp_path: Path) -> None:
    parser = colab_rvc._build_parser()
    # Active host utilities remain intact
    assert parser.parse_args(["auth", "--start"]).command == "auth"
    assert parser.parse_args(["whoami"]).command == "whoami"
    assert parser.parse_args(["build-dataset", "--no-tts"]).no_tts is True

    # Obsolete parallel manual CLI commands are stripped
    for removed in ("train", "cover", "all", "fetch-song", "upload-song"):
        with pytest.raises(SystemExit):
            parser.parse_args([removed])

    # Engine resolution & warm capability readiness helpers
    rvc_resolvers = colab_rvc._CoverLocalResolvers(pth_path=tmp_path / "a.pth")
    assert (
        colab_rvc._resolve_effective_cover_engine(
            None,
            resolvers=rvc_resolvers,
            drive_ref_audio_file_id="",
            drive_pth_file_id="",
            drive_index_file_id="",
        )
        == "rvc"
    )
    assert (
        colab_rvc._resolve_effective_cover_engine(
            None,
            resolvers=rvc_resolvers,
            drive_ref_audio_file_id="drv_ref",
            drive_pth_file_id="",
            drive_index_file_id="",
        )
        == "dual"
    )
    assert not colab_rvc._is_profile_setup_ready(
        False,
        reused_setup_ready=True,
        reused_sep_ready=True,
        reused_svc_ready=False,
        reused_rvc_ready=True,
    )
    assert colab_rvc._is_profile_setup_ready(
        True,
        reused_setup_ready=False,
        reused_sep_ready=False,
        reused_svc_ready=False,
        reused_rvc_ready=True,
    )

    # Setup cache parser & direct output parser
    cache_out = colab_rvc._parse_setup_cache_status(
        colab_rvc.CACHE_STATUS_PREFIX
        + json.dumps({"weight_cache_hit": True, "weight_cache_has_sep_models": True})
    )
    assert cache_out.weight_cache_hit is True
    assert cache_out.weight_cache_has_sep is True
    assert cache_out.venv_cache_hit is None

    assert colab_rvc._parse_direct_cover_outputs("no marker") is None
    parsed = colab_rvc._parse_direct_cover_outputs(
        colab_rvc.DRIVE_OUTPUTS_PREFIX
        + json.dumps(
            {
                "chorus": {"file_id": "c1", "sha256": "a" * 64, "size": 42},
                "full": {"file_id": "f1"},
                "meta": {"engine_used": "seed_vc"},
            }
        )
    )
    assert parsed is not None
    assert parsed[0]["chorus"]["file_id"] == "c1"
    assert parsed[1]["engine_used"] == "seed_vc"


def test_colab_jobs_rvc_refactored_helpers_and_train_handler(tmp_path: Path) -> None:
    rvc_mod = colab_jobs.rvc
    assert rvc_mod._select_primary_candidate([{"engine": "seed_vc", "status": "failed"}]) is None
    picked = rvc_mod._select_primary_candidate(
        [
            {"engine": "seed_vc", "status": "succeeded"},
            {"engine": "yingmusic_svc", "status": "succeeded"},
        ]
    )
    assert picked is not None and picked["engine"] == "yingmusic_svc"

    # RvcTrainHandler direct Drive output + WS fallback upload paths
    dataset_dir = tmp_path / "ds"
    dataset_dir.mkdir()
    (dataset_dir / "dataset.tar.gz").write_bytes(b"tar-bytes")

    uploaded: list[str] = []

    def fake_transport(method: str, url: str, headers: dict, body: bytes | None, timeout: float):
        del headers, timeout
        if method == "GET" and "q=" in url:
            return 200, {}, json.dumps({"files": []}).encode("utf-8")
        if method == "POST" and "/upload/drive/v3/files" in url:
            text = (body or b"").decode("utf-8", errors="ignore")
            meta = json.loads(text.split("\r\n\r\n", 1)[1].split("\r\n--", 1)[0])
            uploaded.append(meta["name"])
            return (
                200,
                {},
                json.dumps({"id": f"up_{len(uploaded)}", "name": meta["name"]}).encode("utf-8"),
            )
        return 404, {}, b"{}"

    cfg = SimpleNamespace(
        dataset_dir=dataset_dir,
        model_dir=tmp_path / "models",
        drive_direct_enabled=True,
        cache_enabled=False,
        cache_venv_enabled=False,
        cache_writeback=False,
    )
    dctx = colab_jobs.DispatchContext(
        drive=colab_jobs.DriveDispatchContext(
            access_token="ya29.train-tok",
            folders=colab_jobs.DriveFoldersContext(
                root="f_root", models="f_models", songs="f_songs", inbox="f_inbox"
            ),
        )
    )
    handler = rvc_mod.RvcTrainHandler()

    # Direct Drive output path
    ctx_direct = colab_jobs.WorkerJobContext(
        job_id="c" * 16,
        job_type="rvc_train",
        gpu_candidates=("H100", "A100"),
        session_name="sess-train-1",
        config=cfg,
        dispatch_context=dctx,
        drive_transport=fake_transport,
        overrides={
            "train_runner": lambda **_kw: {
                "assigned_gpu": "H100",
                "drive_outputs": {
                    "pth": {"file_id": "drv_pth_1", "sha256": "1" * 64},
                    "index": {"file_id": "drv_idx_1", "sha256": "2" * 64},
                },
            }
        },
    )
    res_direct, gpu_direct = handler.run_sync(ctx_direct, rvc_mod.RvcTrainPayload())
    assert gpu_direct == "H100"
    assert res_direct["drive_pth_id"] == "drv_pth_1"
    assert res_direct["drive_index_id"] == "drv_idx_1"
    assert res_direct["acceleration"]["warm_reused"] is False
    assert uploaded == []

    # Fallback local upload path
    pth_local = tmp_path / "hakimi.pth"
    idx_local = tmp_path / "hakimi.index"
    pth_local.write_bytes(b"PTH")
    idx_local.write_bytes(b"IDX")
    ctx_fb = colab_jobs.WorkerJobContext(
        job_id="d" * 16,
        job_type="rvc_train",
        gpu_candidates=("A100",),
        session_name="sess-train-2",
        config=cfg,
        dispatch_context=dctx,
        drive_transport=fake_transport,
        overrides={
            "train_runner": lambda **_kw: {
                "assigned_gpu": "A100",
                "pth_path": pth_local,
                "index_path": idx_local,
                "drive_outputs": None,
            }
        },
    )
    res_fb, gpu_fb = handler.run_sync(ctx_fb, rvc_mod.RvcTrainPayload())
    assert gpu_fb == "A100"
    assert uploaded == ["hakimi.pth", "hakimi.index"]
    assert res_fb["drive_pth_id"] == "up_1"
    assert res_fb["drive_index_id"] == "up_2"
    assert res_fb["pth_sha256"] == hashlib.sha256(b"PTH").hexdigest()

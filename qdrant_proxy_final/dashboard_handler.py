"""DashboardHandler HTTP/API request handler extracted from legacy.py."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler


class _LegacyProxy:
    def __getattr__(self, name: str):
        from . import legacy
        return getattr(legacy, name)

    def __setattr__(self, name: str, value):
        from . import legacy
        setattr(legacy, name, value)

_legacy = _LegacyProxy()

class DashboardHandler(_legacy._SuppressBrokenPipe, BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, payload, status=200):
        body = _legacy.json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ── Unified inbox: agent approvals + experiment approvals + job runs ──

    @staticmethod
    def _orch_artifact_root() -> _legacy.Path:
        env = _legacy.os.environ.get("CONTEXTCUT_ORCH_ARTIFACTS_DIR", "").strip()
        if env:
            return _legacy.Path(env).expanduser()
        return _legacy.Path.home() / ".contextcut" / "orchestrations"

    def _inbox_run_artifact(self, started) -> dict | None:
        root = self._orch_artifact_root()
        if started is None or not root.is_dir():
            return None
        try:
            started_f = float(started)
        except (TypeError, ValueError):
            return None
        best = None
        best_gap = None
        try:
            entries = list(root.iterdir())
        except OSError:
            return None
        for entry in entries:
            if not entry.is_dir():
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if mtime < started_f - 300:
                continue
            gap = abs(mtime - started_f)
            if best_gap is None or gap < best_gap:
                best, best_gap = entry, gap
        if best is None:
            return None
        files = []
        try:
            for f in sorted(best.iterdir()):
                if f.is_file():
                    files.append({"name": f.name, "size": f.stat().st_size})
        except OSError:
            pass
        audio_url = None
        try:
            audio_root = _legacy.Path(_legacy.tts_client.OUTPUT_DIR)
            cand = audio_root / f"handoff-{best.name}.wav"
            if cand.is_file():
                audio_url = f"/outputs/audio/handoff-{best.name}.wav"
        except Exception:
            pass
        return {
            "dir": best.name,
            "files": files[:50],
            "audio_url": audio_url,
            "report_preview": self._inbox_report_preview(best),
        }

    @staticmethod
    def _inbox_report_preview(artifact_dir: _legacy.Path) -> str | None:
        for candidate in ("report.md", "report.txt"):
            path = artifact_dir / candidate
            if path.is_file():
                try:
                    if path.stat().st_size > 60000:
                        return path.read_text(encoding="utf-8", errors="replace")[:60000]
                    return path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    return None
        return None

    def _inbox_agent_items(self, now: float) -> list[dict]:
        items: list[dict] = []
        with _legacy._APPROVALS_LOCK:
            for task_id, gate in list(_legacy._APPROVALS.items()):
                if gate.get("decisions") is not None:
                    continue
                preview = []
                for action in gate.get("actions") or []:
                    args = action.get("args") or {}
                    try:
                        args_text = _legacy.json.dumps(args, ensure_ascii=False)
                    except Exception:
                        args_text = str(args)
                    preview.append(
                        {
                            "name": str(action.get("name", "")),
                            "args_preview": args_text[:300],
                        }
                    )
                items.append(
                    {
                        "kind": "agent_approval",
                        "task_id": task_id,
                        "approval_id": str(gate.get("approval_id", "")),
                        "created": gate.get("created"),
                        "age_seconds": int(now - float(gate.get("created") or now)),
                        "actions": preview,
                    }
                )
        return items

    def _handle_inbox_get(self):
        now = _legacy.time.time()
        items: list[dict] = []
        errors: list[str] = []
        try:
            items.extend(self._inbox_agent_items(now))
        except Exception as exc:
            errors.append(f"agent approvals: {exc}")
        try:
            supervisor = self._experiment_supervisor()
            for approval in supervisor.approvals.list(status="pending", limit=50):
                items.append(
                    {
                        "kind": "experiment_approval",
                        "id": approval.get("id"),
                        "experiment_id": approval.get("experiment_id"),
                        "action": approval.get("action"),
                        "requested_at": approval.get("requested_at"),
                        "payload": approval.get("payload") or {},
                    }
                )
        except Exception as exc:
            errors.append(f"experiment approvals: {exc}")
        try:
            from scheduler import get_scheduler

            for run in get_scheduler().pending_review_runs():
                run["kind"] = "scheduled_run"
                run["failed"] = (run.get("exit_code") or 0) != 0
                run["artifact"] = self._inbox_run_artifact(run.get("started"))
                items.append(run)
        except Exception as exc:
            errors.append(f"scheduled runs: {exc}")
        counts = {
            "agent_approvals": sum(1 for i in items if i["kind"] == "agent_approval"),
            "experiment_approvals": sum(
                1 for i in items if i["kind"] == "experiment_approval"
            ),
            "scheduled_runs": sum(1 for i in items if i["kind"] == "scheduled_run"),
        }
        self._send_json(
            {
                "ok": True,
                "items": items,
                "counts": counts,
                "unread": len(items),
                "errors": errors,
            }
        )

    def _handle_inbox_artifacts_get(self):
        try:
            parsed = _legacy.urllib.parse.urlparse(self.path)
            qs = _legacy.urllib.parse.parse_qs(parsed.query)
            run_id = int((qs.get("run_id") or [""])[0])
        except Exception:
            self._send_json({"ok": False, "error": "run_id is required"}, 400)
            return
        try:
            from scheduler import get_scheduler

            run = get_scheduler().get_run(run_id)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)
            return
        if run is None:
            self._send_json({"ok": False, "error": f"run not found: {run_id}"}, 404)
            return
        self._send_json(
            {
                "ok": True,
                "run": {
                    "run_id": run.get("run_id"),
                    "job_id": run.get("job_id"),
                    "started": run.get("started"),
                    "finished": run.get("finished"),
                    "exit_code": run.get("exit_code"),
                    "log": run.get("log"),
                },
                "artifact": self._inbox_run_artifact(run.get("started")),
            }
        )

    def _handle_inbox_post(self, raw_body):
        try:
            body = _legacy.json.loads(raw_body or b"{}")
            if not isinstance(body, dict):
                raise ValueError("JSON body must be an object")
            action = str(body.get("action", "")).strip()
            decision = str(body.get("decision", "")).strip().lower()
            if action == "agent_decision":
                task_id = str(body.get("task_id", "")).strip()
                approval_id = str(body.get("approval_id", "")).strip()
                if task_id and decision not in ("approve", "reject"):
                    raise ValueError("decision must be approve or reject")
                decisions = (
                    [{"type": "approve"}]
                    if decision == "approve"
                    else [
                        {
                            "type": "reject",
                            "message": str(body.get("message", "") or "Rejected from inbox."),
                        }
                    ]
                )
                gate = None
                stale = False
                with _legacy._APPROVALS_LOCK:
                    gate = _legacy._APPROVALS.get(task_id)
                    if gate:
                        gate_id = str(gate.get("approval_id", "") or "")
                        if approval_id and gate_id and approval_id != gate_id:
                            stale = True
                        else:
                            count = max(1, len(gate.get("actions") or []))
                            gate["decisions"] = decisions * count
                            gate["event"].set()
                if stale:
                    self._send_json(
                        {"ok": False, "error": "approval expired or superseded"}, 409
                    )
                elif not gate:
                    self._send_json(
                        {"ok": False, "error": "no pending approval for task_id"}, 404
                    )
                else:
                    self._send_json({"ok": True})
                return
            if action == "experiment_decision":
                approval_id = str(body.get("approval_id", "")).strip()
                if not approval_id or decision not in ("approve", "reject"):
                    raise ValueError("approval_id and decision are required")
                supervisor = self._experiment_supervisor()
                approval = supervisor.approvals.resolve(
                    approval_id,
                    decision=decision,
                    message=str(body.get("message", "")),
                    resolved_by="inbox",
                )
                self._send_json({"ok": True, "approval": approval})
                return
            if action == "ack_run":
                run_id = int(body.get("run_id", 0))
                from scheduler import get_scheduler

                if not run_id or not get_scheduler().mark_run_reviewed(run_id):
                    self._send_json({"ok": False, "error": "run not found"}, 404)
                else:
                    self._send_json({"ok": True})
                return
            raise ValueError(f"unknown inbox action: {action!r}")
        except (ValueError, TypeError) as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)
        except KeyError as exc:
            self._send_json({"ok": False, "error": str(exc)}, 404)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)

    def _handle_schedules_get(self):
        from scheduler import get_scheduler

        sched = get_scheduler()
        self._send_json(
            {
                "jobs": sched.list_jobs(),
                "runs": sched.recent_runs(25),
                "webhook_secret_configured": bool(
                    _legacy.os.environ.get("CONTEXTCUT_WEBHOOK_SECRET", "").strip()
                ),
            }
        )

    def _handle_schedules_post(self, raw_body):
        from scheduler import get_scheduler

        try:
            body = _legacy.json.loads(raw_body or b"{}")
        except Exception:
            self._send_json({"error": "invalid JSON body"}, status=400)
            return
        sched = get_scheduler()
        action = str(body.get("action", "create")).strip().lower()
        job_id = str(body.get("job_id", "")).strip()
        try:
            if action == "toggle":
                enabled = body.get("enabled")
                job = sched.toggle_job(
                    job_id, enabled=enabled if isinstance(enabled, bool) else None
                )
                if job is None:
                    self._send_json(
                        {"error": f"job '{job_id}' not found"}, status=404
                    )
                    return
                self._send_json({"ok": True, "job": job})
            elif action == "delete":
                if not sched.delete_job(job_id):
                    self._send_json(
                        {"error": f"job '{job_id}' not found"}, status=404
                    )
                    return
                self._send_json({"ok": True})
            else:
                job = sched.upsert_job(
                    job_id=job_id or _legacy.uuid.uuid4().hex[:8],
                    name=str(body.get("name", "")),
                    workspace=str(body.get("workspace", "")),
                    prompt=str(body.get("prompt", "")),
                    interval_seconds=body.get("interval_seconds", 0),
                    enabled=bool(body.get("enabled", True)),
                    trigger=str(body.get("trigger", "cron")),
                )
                self._send_json({"ok": True, "job": job})
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)

    def _handle_webhook_trigger(self, raw_body):
        from scheduler import get_scheduler, webhook_secret_ok

        supplied = self.headers.get("X-Webhook-Token", "")
        if not supplied:
            try:
                supplied = str(_legacy.json.loads(raw_body or b"{}").get("secret", ""))
            except Exception:
                supplied = ""
        if not webhook_secret_ok(supplied):
            self._send_json({"error": "invalid webhook secret"}, status=401)
            return
        try:
            body = _legacy.json.loads(raw_body or b"{}")
        except Exception:
            self._send_json({"error": "invalid JSON body"}, status=400)
            return
        job_id = str(body.get("job_id", "")).strip()
        if not job_id:
            self._send_json({"error": "job_id is required"}, status=400)
            return
        sched = get_scheduler()
        result = sched.trigger_run(
            job_id, event_payload=body.get("event_payload") or None
        )
        if result is None:
            self._send_json({"error": f"job '{job_id}' not found"}, status=404)
            return
        self._send_json({"ok": True, "run": result})

    def _handle_diffusion_test(self):
        started = _legacy.time.monotonic()
        parsed = _legacy.urllib.parse.urlparse(self.path)
        qs = _legacy.urllib.parse.parse_qs(parsed.query)
        url = (qs.get("url") or [""])[0].strip() or _legacy.DIFFUSION_WORKER_URL
        result = {
            "ok": False,
            "enabled": _legacy.DIFFUSION_ENABLED,
            "url": url,
            "latency_ms": 0,
        }
        try:
            with _legacy.urllib.request.urlopen(
                url.rstrip("/") + "/health", timeout=5
            ) as resp:
                payload = _legacy.json.loads(resp.read().decode("utf-8"))
            result.update(
                {
                    "ok": payload.get("status") == "ok",
                    "status": payload.get("status", ""),
                    "models": payload.get("models", []),
                    "active_model": payload.get("active_model"),
                    "vram_allocated_bytes": payload.get("vram_allocated_bytes", 0),
                }
            )
            if not result["ok"]:
                result["error"] = "worker returned a non-ok status"
        except Exception as exc:
            result["error"] = str(exc)[:300]
        result["latency_ms"] = int((_legacy.time.monotonic() - started) * 1000)
        self._send_json(result)

    def _default_strata_metrics_url(self) -> str:
        if _legacy.STRATA_METRICS_URL:
            return _legacy.STRATA_METRICS_URL
        base = (_legacy.get_current_upstream() or _legacy.UPSTREAM or "http://127.0.0.1:8080").rstrip("/")
        parsed = _legacy.urllib.parse.urlparse(base)
        host = parsed.hostname or "127.0.0.1"
        return f"http://{host}:8081/metrics"

    def _handle_strata_metrics(self):
        parsed = _legacy.urllib.parse.urlparse(self.path)
        qs = _legacy.urllib.parse.parse_qs(parsed.query)
        url = (qs.get("url") or [""])[0].strip() or self._default_strata_metrics_url()
        requested_model = (qs.get("model") or [""])[0].strip()
        strata_backend = _legacy._is_strata_request(
            requested_model or _legacy._selected_model,
            _legacy.get_current_upstream(),
            _legacy._provider_name,
        )
        if not url:
            self._send_json({"ok": False, "error": "no strata metrics URL configured", "strata": strata_backend}, 200)
            return
        if not _legacy.is_local_lan_upstream(url):
            self._send_json({"ok": False, "error": "strata metrics URL must be local/LAN", "strata": strata_backend}, 400)
            return
        req = _legacy.urllib.request.Request(url, method="GET")
        _metrics_key = _legacy.STRATA_METRICS_API_KEY or (_legacy.get_current_api_key() or "")
        if _metrics_key:
            req.add_header("Authorization", f"Bearer {_metrics_key}")
        try:
            with _legacy.urllib.request.urlopen(req, timeout=2) as resp:
                raw = _legacy.json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)[:200], "url": url, "strata": strata_backend}, 200)
            return
        live = raw.get("live") if isinstance(raw.get("live"), dict) else {}
        if not strata_backend and live.get("state") in ("generating", "prefilling"):
            strata_backend = True
        totals = raw.get("totals") if isinstance(raw.get("totals"), dict) else {}
        requests = raw.get("requests") if isinstance(raw.get("requests"), list) else []
        last = requests[0] if requests and isinstance(requests[0], dict) else {}
        decode_ms = totals.get("decode_ms")
        out_tok = totals.get("output_tokens")
        avg_decode = None
        try:
            if decode_ms and float(decode_ms) > 0 and out_tok is not None:
                avg_decode = round(float(out_tok) / (float(decode_ms) / 1000.0), 1)
        except Exception:
            avg_decode = None
        self._send_json(
            {
                "ok": True,
                "url": url,
                "strata": strata_backend,
                "state": live.get("state"),
                "live_tok_s": live.get("tok_s"),
                "last_decode_tok_s": last.get("decode_tok_s"),
                "avg_decode_tok_s": avg_decode,
                "output_tokens": out_tok,
            }
        )

    def _handle_diffusion_status(self):
        if not _legacy.DIFFUSION_ENABLED:
            self._send_json({"ok": False, "enabled": False,
                             "error": "local image diffusion is disabled"}, 200)
            return
        try:
            payload = _legacy.diffusion_client._get_json(
                _legacy.DIFFUSION_WORKER_URL + "/health", timeout=5
            )
        except Exception as exc:
            print(f"[diffusion] status error: {exc}", flush=True)
            self._send_json({"ok": False, "enabled": True,
                             "error": str(exc)[:300]}, 200)
            return
        result = {"ok": payload.get("status") == "ok", "enabled": True}
        result.update(payload)
        self._send_json(result)

    def _serve_output_audio(self):
        name = _legacy.urllib.parse.unquote(self.path.split("?", 1)[0].rsplit("/", 1)[-1])
        target = (
            _legacy.tts_client.OUTPUT_DIR / name if name else _legacy.tts_client.OUTPUT_DIR
        ).resolve()
        if (
            not name
            or name != _legacy.os.path.basename(name)
            or not target.is_relative_to(_legacy.tts_client.OUTPUT_DIR)
            or target.suffix.lower() not in (
                ".wav",
                ".pcm",
                ".mp3",
                ".flac",
                ".opus",
                ".aac",
            )
            or not target.is_file()
        ):
            self._send_json({"error": "not found"}, 404)
            return
        body = target.read_bytes()
        self.send_response(200)
        self.send_header(
            "Content-Type", _legacy.tts_client.content_type(target.suffix.lstrip("."))
        )
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_tts_events(self):
        parsed = _legacy.urllib.parse.urlparse(self.path)
        qs = _legacy.urllib.parse.parse_qs(parsed.query)
        try:
            since = max(0, int((qs.get("since") or ["0"])[0]))
        except (TypeError, ValueError):
            since = 0
        if not _legacy.TTS_ENABLED:
            self._send_json(
                {
                    "ok": False,
                    "enabled": False,
                    "since": since,
                    "latest": _legacy.latest_tts_event_seq(),
                    "events": [],
                    "error": "local text-to-speech is disabled",
                }
            )
            return
        self._send_json(
            {
                "ok": True,
                "since": since,
                "latest": _legacy.latest_tts_event_seq(),
                "events": _legacy.get_tts_events(since),
                "role_voices": _legacy.tts_client.ROLE_VOICES,
            }
        )

    def _handle_tts_announce(self, raw_body):
        if not _legacy.TTS_ENABLED:
            self._send_json(
                {"ok": False, "error": "local text-to-speech is disabled"}, 503
            )
            return
        try:
            body = _legacy.json.loads(raw_body or b"{}")
        except Exception:
            self._send_json({"ok": False, "error": "invalid JSON body"}, 400)
            return
        if not isinstance(body, dict):
            self._send_json({"ok": False, "error": "invalid JSON body"}, 400)
            return
        try:
            result = _legacy.announce_tts_event(body)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)
            return
        self._send_json(result)

    def _handle_context_mode_stats(self):
        try:
            import context_mode_store as _cms

            payload = _cms.get_session_savings()
            if isinstance(payload, dict):
                payload["fast_routed"] = _legacy._ROUTE_STATS.get("fast_routed", 0)
                payload["deep_routed"] = _legacy._ROUTE_STATS.get("deep_routed", 0)
                payload["last_route_reason"] = _legacy._ROUTE_STATS.get("last_route_reason", "")
            self._send_json(payload)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)[:200]}, 200)

    def _handle_jepa_stats(self):
        jp = _legacy._get_jepa()
        if jp is None:
            self._send_json({
                "ok": True,
                "enabled": False,
                "reason": "jepa module unavailable",
                "filtered_duplicates": 0,
                "indexed_latents": 0,
                "lazy_decodes_triggered": 0,
                "cache_hits": 0,
                "jepa_sidecar_healthy": False,
            })
            return
        try:
            self._send_json({"ok": True, **jp.get_stats()})
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)[:300]}, 500)

    def _handle_tts_status(self):
        if not _legacy.TTS_ENABLED:
            self._send_json(
                {
                    "ok": False,
                    "enabled": False,
                    "error": "local text-to-speech is disabled",
                }
            )
            return
        self._send_json(_legacy.tts_client.health())

    def _handle_tts_voices(self):
        if not _legacy.TTS_ENABLED:
            self._send_json(
                {
                    "ok": False,
                    "enabled": False,
                    "error": "local text-to-speech is disabled",
                },
                503,
            )
            return
        self._send_json(
            {
                "ok": True,
                "voices": list(_legacy.tts_client.voices()),
                "models": list(_legacy.tts_client.models()),
                "default_voice": _legacy.tts_client.normalize_voice(),
                "aliases": _legacy.tts_client.VOICE_ALIASES,
                "role_voices": _legacy.tts_client.ROLE_VOICES,
            }
        )

    def _handle_tts_test(self):
        started = _legacy.time.monotonic()
        parsed = _legacy.urllib.parse.urlparse(self.path)
        qs = _legacy.urllib.parse.parse_qs(parsed.query)
        url = (qs.get("url") or [""])[0].strip().rstrip("/") or _legacy.TTS_BASE_URL
        root = url[:-3].rstrip("/") if url.endswith("/v1") else url
        result = {
            "ok": False,
            "enabled": _legacy.TTS_ENABLED,
            "url": url,
            "latency_ms": 0,
        }
        try:
            with _legacy.urllib.request.urlopen(root + "/health", timeout=5) as resp:
                payload = _legacy.json.loads(resp.read().decode("utf-8"))
            status_code = int(resp.status)
            result.update(
                {
                    "ok": status_code == 200,
                    "status_code": status_code,
                    "status": payload.get("status", "")
                    if isinstance(payload, dict)
                    else "",
                }
            )
            if not result["ok"]:
                result["error"] = "service returned a non-200 status"
        except Exception as exc:
            result["error"] = str(exc)[:300]
        result["latency_ms"] = int((_legacy.time.monotonic() - started) * 1000)
        self._send_json(result)

    def _handle_tts_speak(self, raw_body):
        if not _legacy.TTS_ENABLED:
            self._send_json(
                {"ok": False, "error": "local text-to-speech is disabled"}, 503
            )
            return
        try:
            body = _legacy.json.loads(raw_body or b"{}")
        except Exception:
            self._send_json({"ok": False, "error": "invalid JSON body"}, 400)
            return
        if not isinstance(body, dict):
            self._send_json({"ok": False, "error": "invalid JSON body"}, 400)
            return
        voice = str(body.get("voice") or "").strip()
        role = str(body.get("role") or "").strip().lower()
        segments = body.get("segments")
        if segments:
            text = _legacy.tts_client.compose_briefing(segments)
        else:
            text = _legacy.tts_client.strip_markdown(body.get("text") or "")
            if text and not voice and role in _legacy.tts_client.ROLE_VOICES:
                selected = _legacy.tts_client.normalize_voice(_legacy.tts_client.ROLE_VOICES[role])
                label = _legacy.tts_client.ROLE_LABELS.get(role, "")
                marker = _legacy.re.match(r"^(\[[a-z]+\]\s*)", text)
                if marker:
                    prefix = marker.group(1)
                    remainder = text[marker.end():]
                    if label and not remainder.startswith(label + ". "):
                        text = f"{prefix}{label}. {remainder}"
                else:
                    text = f"[{selected}] {label}. {text}" if label else f"[{selected}] {text}"
        if not text:
            self._send_json({"ok": False, "error": "no speakable text"}, 400)
            return
        try:
            result = _legacy.tts_client.save_speech(
                text,
                voice=voice or None,
                response_format=str(body.get("response_format") or "") or None,
                speed=body.get("speed", 1.0),
            )
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)[:300]}, 502)
            return
        result["text"] = text[:500]
        self._send_json(result)

    def _experiment_supervisor(self):
        from supervisor import Supervisor

        return Supervisor()

    def _handle_experiment_get(self):
        parsed = _legacy.urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = _legacy.urllib.parse.parse_qs(parsed.query)
        try:
            supervisor = self._experiment_supervisor()
            if path == "/api/experiments":
                status = (qs.get("status") or [None])[0]
                limit = int((qs.get("limit") or ["50"])[0])
                self._send_json(
                    {
                        "ok": True,
                        "experiments": supervisor.store.list(
                            status=status, limit=limit
                        ),
                    }
                )
                return
            if path.startswith("/api/experiments/"):
                experiment_id = path.rsplit("/", 1)[-1]
                detail = supervisor.store.detail(experiment_id)
                if detail.get("approval_id"):
                    try:
                        detail["approval"] = supervisor.approvals.get(
                            detail["approval_id"]
                        )
                    except KeyError:
                        detail["approval"] = None
                self._send_json({"ok": True, "experiment": detail})
                return
            if path == "/api/approvals":
                status = (qs.get("status") or ["pending"])[0]
                if status == "all":
                    status = None
                limit = int((qs.get("limit") or ["50"])[0])
                approvals = supervisor.approvals.list(status=status, limit=limit)
                try:
                    tool_approvals = [
                        a
                        for a in _legacy.list_hitl_approvals(limit=limit)
                        if status is None or a.get("status") == status
                    ]
                except Exception:
                    tool_approvals = []
                self._send_json(
                    {
                        "ok": True,
                        "approvals": approvals,
                        "tool_approvals": tool_approvals,
                    }
                )
                return
            self._send_json({"ok": False, "error": "not found"}, 404)
        except KeyError as exc:
            self._send_json({"ok": False, "error": str(exc)}, 404)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)

    def _handle_experiment_post(self, raw_body):
        parsed = _legacy.urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")
        try:
            body = _legacy.json.loads(raw_body or b"{}")
            if not isinstance(body, dict):
                raise ValueError("JSON body must be an object")
        except Exception as exc:
            self._send_json({"ok": False, "error": f"invalid JSON: {exc}"}, 400)
            return
        try:
            supervisor = self._experiment_supervisor()
            if path == "/api/experiments":
                queries = body.get("queries", [])
                if isinstance(queries, str):
                    queries = _legacy.re.split(r"[,\n]", queries)
                if not isinstance(queries, list):
                    raise ValueError("queries must be a list or comma-separated string")
                content_root = str(body.get("content_root") or "").strip()
                if not content_root:
                    raise ValueError("content_root is required")
                agent_mode = str(body.get("agent_mode") or "rule").strip().lower()
                if agent_mode not in {"rule", "llm"}:
                    raise ValueError("agent_mode must be rule or llm")
                max_steps = max(1, int(body.get("max_steps", 12)))
                experiment = supervisor.create(
                    objective=str(body.get("objective") or "").strip(),
                    site=str(body.get("site") or "").strip(),
                    page=str(body.get("page") or "").strip(),
                    queries=queries,
                    target_metric=str(
                        body.get("target_metric") or "aeo_citation_rate"
                    ).strip(),
                    content_root=content_root,
                    publish_root=body.get("publish_root") or None,
                    variant_scenario=str(
                        body.get("scenario")
                        or body.get("variant_scenario")
                        or "improved"
                    ).strip(),
                    min_lift=float(body.get("min_lift", 0.05)),
                    agent_mode=agent_mode,
                    budget={"max_steps": max_steps},
                )
                self._send_json({"ok": True, "experiment": experiment}, 201)
                return
            if path.startswith("/api/experiments/") and path.endswith("/approve"):
                parts = path.split("/")
                experiment_id = parts[-2] if len(parts) >= 2 else ""
                if not experiment_id:
                    raise ValueError("experiment id is required")
                decision = str(body.get("decision") or "approve").strip().lower()
                message = str(body.get("message") or "")
                resolved_by = str(body.get("resolved_by") or "dashboard")
                if decision == "approve":
                    experiment = supervisor.approve(
                        experiment_id,
                        message=message,
                        resolved_by=resolved_by,
                    )
                elif decision == "reject":
                    experiment = supervisor.reject(
                        experiment_id,
                        message=message,
                        resolved_by=resolved_by,
                    )
                else:
                    raise ValueError("decision must be approve or reject")
                self._send_json({"ok": True, "experiment": experiment})
                return
            self._send_json({"ok": False, "error": "not found"}, 404)
        except KeyError as exc:
            self._send_json({"ok": False, "error": str(exc)}, 404)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)

    def do_GET(self):
        path = _legacy.urllib.parse.urlparse(self.path).path
        if path == "/api/diffusion/test":
            self._handle_diffusion_test()
            return
        if path == "/api/diffusion/status":
            self._handle_diffusion_status()
            return
        if path == "/api/strata/metrics":
            self._handle_strata_metrics()
            return
        if path == "/api/context-mode/stats":
            self._handle_context_mode_stats()
            return
        if path == "/api/watches":
            try:
                from proactive_daemon import list_watches
                self._send_json({"ok": True, "watches": list_watches()})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:200]}, 500)
            return
        if path == "/api/alerts":
            try:
                from proactive_daemon import list_alerts
                alerts = list_alerts(limit=100)
                unread = sum(1 for a in alerts if not a.get("read"))
                self._send_json({"ok": True, "alerts": alerts, "unread": unread})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:200]}, 500)
            return
        if path == "/api/endpoints/discover":
            try:
                from concurrent.futures import ThreadPoolExecutor
                import urllib.request as _urlreq

                _candidates = [
                    ("llm", "ollama", "http://127.0.0.1:11434/api/tags"),
                    ("llm", "ollama", "http://192.168.137.1:11434/api/tags"),
                    ("diffusion", "diffusion", "http://127.0.0.1:8189/health"),
                    ("diffusion", "diffusion", "http://192.168.137.1:8189/health"),
                    ("diffusion", "diffusion", "http://127.0.0.1:8189/"),
                    ("diffusion", "diffusion", "http://192.168.137.1:8189/"),
                    ("tts", "tts", "http://127.0.0.1:8000/v1/models"),
                    ("tts", "tts", "http://192.168.137.1:8000/v1/models"),
                    ("tts", "tts", "http://127.0.0.1:8001/v1/models"),
                    ("tts", "tts", "http://192.168.137.1:8001/v1/models"),
                    ("jepa", "jepa", "http://127.0.0.1:8190/health"),
                    ("jepa", "jepa", "http://192.168.137.1:8190/health"),
                    ("llm", "llamacpp", "http://127.0.0.1:9931/v1/models"),
                    ("llm", "llamacpp", "http://192.168.137.1:9931/v1/models"),
                    ("llm", "openai-compat", "http://127.0.0.1:8080/v1/models"),
                    ("llm", "openai-compat", "http://192.168.137.1:8080/v1/models"),
                    ("comfyui", "comfyui", "http://127.0.0.1:8188/system_stats"),
                    ("comfyui", "comfyui", "http://192.168.137.1:8188/system_stats"),
                ]

                def _probe(item):
                    role, name, url = item
                    try:
                        req = _urlreq.Request(url, method="GET")
                        with _urlreq.urlopen(req, timeout=0.35) as resp:
                            status = resp.status
                    except _urlreq.HTTPError as e:
                        status = e.code
                    except Exception:
                        return None
                    if status >= 500:
                        return None
                    base_url = url
                    if url.endswith("/api/tags"):
                        base_url = url[:-len("/api/tags")]
                    elif url.endswith("/v1/models"):
                        base_url = url[:-len("/models")]
                    elif url.endswith("/system_stats"):
                        base_url = url[:-len("/system_stats")]
                    elif url.endswith("/health"):
                        base_url = url[:-len("/health")]
                    elif url.endswith("/"):
                        base_url = url[:-1]
                    return {"role": role, "name": name, "url": base_url, "status": status}

                seen = set()
                endpoints = []
                with ThreadPoolExecutor(max_workers=8) as ex:
                    for result in ex.map(_probe, _candidates):
                        if result is None:
                            continue
                        key = (result["role"], result["url"])
                        if key in seen:
                            continue
                        seen.add(key)
                        endpoints.append(result)
                self._send_json({"ok": True, "endpoints": endpoints})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:200]}, 500)
            return
        if path == "/api/preferences":
            try:
                from context_mode_store import ContextModeStore
                with ContextModeStore("default") as _ps:
                    prefs = _ps.list_preferences(limit=200)
                self._send_json({"ok": True, "preferences": prefs})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:200]}, 500)
            return
        if path == "/api/router/stats":
            try:
                hitl_raw = _legacy.os.environ.get("CONTEXTCUT_HITL_GATE_ENABLED", "").strip().lower()
                hitl_gate_enabled = hitl_raw in ("1","true","yes","on") if hitl_raw else False
                self._send_json({
                    "ok": True,
                    "enabled": bool(_legacy.FAST_ROUTER_ENABLED),
                    "fast_model": _legacy.FAST_MODEL,
                    "fast_max_tokens": int(_legacy.FAST_MAX_TOKENS),
                    "fast_routed": int(_legacy._ROUTE_STATS.get("fast_routed", 0)),
                    "deep_routed": int(_legacy._ROUTE_STATS.get("deep_routed", 0)),
                    "last_route_reason": str(_legacy._ROUTE_STATS.get("last_route_reason", "")),
                    "hitl_gate_enabled": bool(hitl_gate_enabled),
                    "header": "X-ContextCut-Model-Lock: 1",
                })
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:200]}, 500)
            return
        if path == "/api/approvals":
            # Preserve existing experiment approvals API as-is.
            self._handle_experiment_get()
            return
        if path == "/api/jepa/stats":
            self._handle_jepa_stats()
            return
        if path == "/api/jepa/points":
            try:
                qs = _legacy.urllib.parse.parse_qs(_legacy.urllib.parse.urlparse(self.path).query)
                limit = max(1, min(200, int(qs.get("limit", ["50"])[0])))
                opener = _legacy.urllib.request.build_opener(_legacy.urllib.request.ProxyHandler({}))
                req = _legacy.urllib.request.Request(
                    "http://127.0.0.1:6333/collections/contextcut_mm_latent/points/scroll",
                    data=_legacy.json.dumps({"limit": limit, "with_payload": True, "with_vector": False}).encode(),
                    headers={"Content-Type": "application/json"},
                )
                with opener.open(req, timeout=15) as resp:
                    raw_pts = _legacy.json.loads(resp.read().decode()).get("result", {}).get("points", [])
                pts = []
                for pt in raw_pts:
                    pl = pt.get("payload") or {}
                    pts.append({
                        "id": str(pt.get("id")),
                        "artifact_path": pl.get("artifact_path"),
                        "decoded": bool(pl.get("decoded") and pl.get("decoded_text")),
                        "decoded_text": pl.get("decoded_text"),
                        "decoded_at": pl.get("decoded_at"),
                        "created_at": pl.get("created_at"),
                    })
                pts.sort(key=lambda x: x.get("decoded_at") or x.get("created_at") or 0.0, reverse=True)
                body = _legacy.json.dumps({"ok": True, "points": pts}).encode()
                self.send_response(200)
            except Exception as _je:
                body = _legacy.json.dumps({"ok": False, "error": str(_je), "points": []}).encode()
                self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path.startswith("/api/jepa/artifact/"):
            import mimetypes
            point_id = _legacy.urllib.parse.unquote(path.split("/api/jepa/artifact/", 1)[1].strip("/"))
            try:
                opener = _legacy.urllib.request.build_opener(_legacy.urllib.request.ProxyHandler({}))
                q_url = f"http://127.0.0.1:6333/collections/contextcut_mm_latent/points/{_legacy.urllib.parse.quote(point_id)}"
                with opener.open(q_url, timeout=10) as resp:
                    pl = (_legacy.json.loads(resp.read().decode()).get("result") or {}).get("payload") or {}
                ap = (pl.get("artifact_path") or pl.get("image_path") or pl.get("path") or "").strip()
                roots = [
                    _legacy.Path("~/contextcut/artifacts/mm").expanduser().resolve(),
                    _legacy.Path("~/dev/ContextCut-PRO/artifacts/mm").expanduser().resolve(),
                ]
                target = None
                if ap:
                    cand = _legacy.Path(ap).expanduser()
                    if not cand.is_absolute():
                        cand = _legacy.Path("~/contextcut").expanduser() / cand
                    cand = cand.resolve()
                    for root in roots:
                        if cand.is_relative_to(root) and cand.is_file():
                            target = cand
                            break
                if target is None:
                    for root in roots:
                        for ext in (".png", ".jpg", ".jpeg", ".webp"):
                            alt = (root / f"{point_id.replace('-', '')}{ext}").resolve()
                            if alt.is_file():
                                target = alt
                                break
                        if target is not None:
                            break
                if target is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                data = target.read_bytes()
                mime = mimetypes.guess_type(str(target))[0] or "image/png"
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception:
                self.send_response(404)
                self.end_headers()
            return
        if path == "/api/tts/events":
            self._handle_tts_events()
            return
        if path == "/api/tts/status":
            self._handle_tts_status()
            return
        if path == "/api/tts/test":
            self._handle_tts_test()
            return
        if path == "/api/tts/voices":
            self._handle_tts_voices()
            return
        if path == "/api/schedules":
            self._handle_schedules_get()
            return
        if path == "/api/inbox":
            self._handle_inbox_get()
            return
        if path == "/api/inbox/artifacts":
            self._handle_inbox_artifacts_get()
            return
        if path.startswith("/outputs/audio/"):
            self._serve_output_audio()
            return
        if self.path.startswith("/api/experiments") or self.path.startswith(
            "/api/approvals"
        ):
            self._handle_experiment_get()
            return
        if self.path.startswith("/api/security/alerts"):
            try:
                parsed = _legacy.urllib.parse.urlparse(self.path)
                qs = _legacy.urllib.parse.parse_qs(parsed.query)
                limit = int((qs.get("limit") or ["50"])[0])
            except Exception:
                limit = 50
            body = _legacy.json.dumps(
                {
                    "alerts": _legacy.get_recent_alerts(limit),
                    "latest_seq": _legacy.latest_seq(),
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/log":
            with _legacy._lock:
                rows = list(_legacy._log)
            body = _legacy.json.dumps(rows).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/api/session/recall/"):
            sid = self.path.split("/api/session/recall/")[-1]
            data = {"ok": False, "error": "Session not found"}
            with _legacy._lock:
                if sid in _legacy._sessions:
                    s = _legacy._sessions[sid]
                    total_tok = sum(_legacy.count_tokens(m["content"]) for m in s["history"])
                    safe_history = []
                    for m in s["history"]:
                        entry = dict(m)
                        if entry.get("scan_html"):
                            entry["scan_html"] = _legacy.sanitize_scan_html(entry["scan_html"])
                        safe_history.append(entry)
                    data = {
                        "ok": True,
                        "session": {
                            "id": sid,
                            "history": safe_history,
                            "msg_count": s["msg_count"],
                            "created": s["created"],
                            "total_tokens": total_tok,
                            "ctx_limit_reached": s.get("ctx_limit_reached", False),
                            "task_id": s.get("task_id", ""),
                        },
                    }
                else:
                    try:
                        db = _legacy._get_db()
                        cur = db.execute(
                            "SELECT id, title, created, msg_count, total_tokens, ctx_limit_reached, preview, task_id FROM sessions WHERE id=?",
                            (sid,),
                        )
                        row = cur.fetchone()
                        if row:
                            mcur = db.execute(
                                "SELECT role, content, scan_html FROM messages WHERE session_id=? ORDER BY position",
                                (sid,),
                            )
                            history = []
                            for row in mcur.fetchall():
                                entry = {"role": row[0], "content": row[1]}
                                if row[2]:
                                    entry["scan_html"] = _legacy.sanitize_scan_html(row[2])
                                history.append(entry)
                            # (migrated global to _legacy)
                            _legacy._current_sid = sid
                            _legacy._sessions[sid] = {
                                "history": list(history),
                                "msg_count": row[3] or len(history),
                                "created": row[2],
                                "ctx_limit_reached": bool(row[5]),
                                "task_id": row[7] or "",
                                "_db_inserted": True,
                            }
                            data = {
                                "ok": True,
                                "session": {
                                    "id": row[0],
                                    "title": row[1],
                                    "created": row[2],
                                    "msg_count": row[3] or len(history),
                                    "total_tokens": row[4],
                                    "ctx_limit_reached": bool(row[5]),
                                    "preview": row[6],
                                    "task_id": row[7] or "",
                                    "history": history,
                                },
                            }
                        db.close()
                    except Exception as e:
                        print(f"[contextcut] Recall DB error: {e}")
            body = _legacy.json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/logs/export":
            with _legacy._lock:
                rows = list(_legacy._log)
            lines = ["ts,query,tokens_before,tokens_after,pct,hits"]
            for r in rows:
                if r.get("type") == "provider_switch":
                    continue
                hits = "; ".join(
                    f"{h['source'].replace('.md', '')} ({h['score']})"
                    for h in r.get("hits", [])
                )
                q = r["query"].replace('"', '""')
                lines.append(
                    f'{r["ts"]},"{q}",{r["tokens_before"]},{r["tokens_after"]},{r["pct"]},"{hits}"'
                )
            body = "\n".join(lines).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv")
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="contextcut-audit-{_legacy.datetime.now().strftime("%Y%m%d")}.csv"',
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/tags":
            try:
                upstream = _legacy.get_current_upstream()
                api_key = _legacy.get_current_api_key()

                if _legacy._provider_name == "Ollama":
                    req = _legacy.urllib.request.Request(f"{upstream}/api/tags", method="GET")
                    with _legacy.urllib.request.urlopen(req, timeout=5) as r:
                        data = _legacy.json.loads(r.read().decode("utf-8"))
                        if _legacy._local_only:
                            models = [
                                {"name": m["name"]}
                                for m in data.get("models", [])
                                if "cloud" not in m["name"].lower()
                            ]
                        else:
                            models = [
                                {"name": m["name"]} for m in data.get("models", [])
                            ]
                        body = _legacy.json.dumps({"models": models, "model": _legacy._selected_model}, ensure_ascii=True).encode(
                            "utf-8"
                        )
                else:
                    url = f"{upstream}/v1/models"
                    req = _legacy.urllib.request.Request(url, method="GET")
                    if api_key:
                        req.add_header("Authorization", f"Bearer {api_key}")
                    req.add_header("Accept", "application/json")
                    with _legacy.urllib.request.urlopen(req, timeout=10) as r:
                        raw = r.read()
                        if r.headers.get("Content-Encoding") == "gzip":
                            import gzip

                            raw = gzip.decompress(raw)
                        data = _legacy.json.loads(raw.decode("utf-8"))
                        raw_models = data.get("data", [])
                        if _legacy._free_only:

                            def _is_free(m):
                                p = m.get("pricing", {})
                                return (
                                    p.get("prompt", "0") == "0"
                                    and p.get("completion", "0") == "0"
                                )

                            models = [
                                {"name": m.get("id", str(m))}
                                for m in raw_models
                                if _is_free(m)
                            ]
                        else:
                            models = [{"name": m.get("id", str(m))} for m in raw_models]
                        models.sort(key=lambda x: x["name"])
                        body = _legacy.json.dumps({"models": models, "model": _legacy._selected_model}, ensure_ascii=True).encode(
                            "utf-8"
                        )

                if _legacy.DIFFUSION_ENABLED:
                    known = {m["name"] for m in models}
                    models.extend(
                        {"name": name}
                        for name in _legacy.diffusion_model_names()
                        if name not in known
                    )
                    body = _legacy.json.dumps({"models": models, "model": _legacy._selected_model}, ensure_ascii=True).encode(
                        "utf-8"
                    )

                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as e:
                safe_msg = (
                    str(e)[:100].encode("ascii", errors="replace").decode("ascii")
                )
                err_body = _legacy.json.dumps(
                    {"models": [], "error": safe_msg}, ensure_ascii=True
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err_body)))
                self.end_headers()
                self.wfile.write(err_body)
            return

        if self.path == "/api/settings/models":
            # POST only — handled below in do_POST
            self.send_response(405)
            self.end_headers()
            self.wfile.write(b"Method Not Allowed")
            return
        if self.path == "/api/session/new":
            sid = _legacy.new_session()
            body = _legacy.json.dumps({"session_id": sid}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/session/history":
            with _legacy._lock:
                sessions = {
                    sid: {"msg_count": s["msg_count"], "created": s["created"]}
                    for sid, s in _legacy._sessions.items()
                }
            body = _legacy.json.dumps({"sessions": sessions}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/sessions/archive" or self.path.startswith(
            "/api/sessions/archive?"
        ):
            from _legacy.urllib.parse import urlparse, parse_qs

            q = (
                (parse_qs(urlparse(self.path).query).get("q") or [""])[0]
                .strip()
                .lower()
            )
            archive = []
            try:
                db = _legacy._get_db()
                if q:
                    cur = db.execute(
                        "SELECT id, title, created, msg_count, total_tokens, ctx_limit_reached, preview FROM sessions WHERE LOWER(title) LIKE ? OR LOWER(preview) LIKE ? OR id IN (SELECT DISTINCT session_id FROM messages WHERE LOWER(content) LIKE ?) ORDER BY created DESC LIMIT 50",
                        (f"%{q}%", f"%{q}%", f"%{q}%"),
                    )
                else:
                    cur = db.execute(
                        "SELECT id, title, created, msg_count, total_tokens, ctx_limit_reached, preview FROM sessions ORDER BY created DESC LIMIT 50"
                    )
                for row in cur.fetchall():
                    archive.append(
                        {
                            "id": row[0],
                            "title": row[1] or "",
                            "created": row[2],
                            "msg_count": row[3],
                            "total_tokens": row[4],
                            "ctx_limit_reached": bool(row[5]),
                            "preview": row[6] or "",
                        }
                    )
                db.close()
            except Exception as e:
                print(f"[contextcut] Archive query error: {e}")
            body = _legacy.json.dumps(archive).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/context/clear":
            # (migrated global to _legacy)
            with _legacy._lock:
                _legacy._response_cache.clear()
                _legacy._stats = {
                    "total_requests": 0,
                    "total_saved": 0,
                    "max_tokens_seen": 0,
                    "last_seen": None,
                    "start_time": _legacy.datetime.now().isoformat(),
                    "cache_hits": 0,
                }
                _legacy._log.clear()
                _legacy._sessions.clear()
            print("[contextcut] Context cache, sessions, and monitor history cleared")
            resp = _legacy.json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            return
        if self.path == "/api/embed/config":
            cfg = {
                "mode": _legacy._EMBED_MODE,
                "voyage_key": _legacy._VK[:8] + "..."
                if _legacy._VK and _legacy._EMBED_MODE == "voyage"
                else "",
                "ollama_model": _legacy._LOCAL_EMBED if _legacy._EMBED_MODE == "ollama" else "",
                "ollama_url": _legacy.UPSTREAM,
                "kb_dir": str(_legacy.KB_DIR),
            }
            body = _legacy.json.dumps(cfg).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/knowledge/glossary":
            body = _legacy.json.dumps(_legacy.load_glossary()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/knowledge/curations":
            body = _legacy.json.dumps(_legacy.load_curations()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/knowledge/files":
            import glob as _glob

            all_files = sorted(
                f
                for f in _legacy.KB_DIR.iterdir()
                if f.is_file() and f.suffix.lower() in _legacy.ALLOWED_EXT
            )
            files = []
            for f in all_files:
                files.append(
                    {
                        "name": f.name,
                        "path": str(f),
                        "size": f.stat().st_size,
                        "modified": _legacy.datetime.fromtimestamp(
                            f.stat().st_mtime
                        ).isoformat(),
                    }
                )
            body = _legacy.json.dumps({"files": files, "kb_dir": str(_legacy.KB_DIR)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/api/knowledge/read"):
            from _legacy.urllib.parse import urlparse, parse_qs

            qs = parse_qs(urlparse(self.path).query)
            fp = qs.get("path", [None])[0]
            if not fp:
                body = _legacy.json.dumps({"error": "path required"}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            fpath = _legacy.Path(fp)
            if (
                not fpath.suffix.lower() in _legacy.ALLOWED_EXT
                or not fpath.resolve()
                .absolute()
                .as_posix()
                .startswith(_legacy.KB_DIR.resolve().absolute().as_posix())
            ):
                body = _legacy.json.dumps({"error": "Forbidden"}).encode()
                self.send_response(403)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if not fpath.exists():
                body = _legacy.json.dumps({"error": "Not found"}).encode()
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            BINARY_EXTS = {".pdf", ".docx", ".xlsx"}
            if fpath.suffix.lower() in BINARY_EXTS:
                body = _legacy.json.dumps(
                    {"name": fpath.name, "content": None, "binary": True}
                ).encode()
            else:
                content = fpath.read_text(encoding="utf-8", errors="replace")
                body = _legacy.json.dumps({"name": fpath.name, "content": content}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/license":
            body = _legacy.json.dumps(_legacy.check_license_status()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/stats":
            body = _legacy.json.dumps(_legacy.make_stats_json()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/demo/seed":
            demo_queries = [
                (
                    "What are the key terms in this non-compete clause?",
                    142,
                    2870,
                    [
                        {"source": "lawyer-smb-CONTRACT.md", "score": 0.81},
                        {"source": "lawyer-smb-EMPLOYMENT.md", "score": 0.67},
                    ],
                ),
                (
                    "Summarize the discovery deadline for the Johnson case",
                    98,
                    3240,
                    [
                        {"source": "lawyer-lit-DISCOVERY.md", "score": 0.88},
                        {"source": "lawyer-lit-MOTIONS.md", "score": 0.62},
                    ],
                ),
                (
                    "What is the QBI deduction limit for 2025?",
                    72,
                    1810,
                    [
                        {"source": "cpa-smb-QBI.md", "score": 0.91},
                        {"source": "cpa-smb-SELFEMPLOYED.md", "score": 0.73},
                    ],
                ),
                (
                    "Draft a motion to compel based on these facts",
                    185,
                    4620,
                    [
                        {"source": "lawyer-lit-MOTIONS.md", "score": 0.85},
                        {"source": "lawyer-lit-DISCOVERY.md", "score": 0.71},
                        {"source": "base-DRAFTING.md", "score": 0.59},
                    ],
                ),
                (
                    "Explain the HIPAA privacy rule for patient records",
                    108,
                    2980,
                    [
                        {"source": "doctor-PATIENT.md", "score": 0.87},
                        {"source": "doctor-PRACTICE.md", "score": 0.69},
                        {"source": "base-COMPLIANCE.md", "score": 0.55},
                    ],
                ),
                (
                    "What are the earnest money requirements in Texas?",
                    64,
                    1430,
                    [
                        {"source": "realtor-CONTRACT.md", "score": 0.83},
                        {"source": "realtor-DISCLOSURE.md", "score": 0.74},
                    ],
                ),
                (
                    "Calculate the capital gains on this property sale",
                    125,
                    3950,
                    [
                        {"source": "cpa-personal-INVESTMENT.md", "score": 0.78},
                        {"source": "cpa-personal-INCOME.md", "score": 0.65},
                    ],
                ),
                (
                    "What are the zoning restrictions for mixed-use development?",
                    88,
                    2110,
                    [
                        {"source": "architect-REGULATORY.md", "score": 0.86},
                        {"source": "lawyer-re-ZONING.md", "score": 0.72},
                    ],
                ),
                (
                    "Summarize the engagement letter for the Smith consulting project",
                    112,
                    2560,
                    [
                        {"source": "consultant-ENGAGEMENT.md", "score": 0.89},
                        {"source": "consultant-DELIVERABLE.md", "score": 0.61},
                    ],
                ),
                (
                    "Draft a closing statement for the Oakwood property transfer",
                    156,
                    4780,
                    [
                        {"source": "lawyer-re-CLOSING.md", "score": 0.82},
                        {"source": "lawyer-re-PURCHASE.md", "score": 0.68},
                        {"source": "realtor-CONTRACT.md", "score": 0.56},
                    ],
                ),
                (
                    "What are the encryption requirements for client data under GDPR?",
                    95,
                    1690,
                    [
                        {"source": "tech-PRIVACY.md", "score": 0.84},
                        {"source": "base-COMPLIANCE.md", "score": 0.70},
                        {"source": "base-ETHICS.md", "score": 0.52},
                    ],
                ),
                (
                    "Review this trust distribution schedule for compliance",
                    134,
                    3170,
                    [
                        {"source": "advisor-ESTATE.md", "score": 0.90},
                        {"source": "cpa-personal-ESTATE.md", "score": 0.77},
                    ],
                ),
            ]
            now = _legacy.time.time()
            with _legacy._lock:
                _legacy._log.clear()
                total_before = total_after = 0
                for i, (q, b, a, hits) in enumerate(demo_queries):
                    ts = _legacy.datetime.fromtimestamp(
                        now - (len(demo_queries) - i) * 120
                    ).strftime("%H:%M:%S")
                    pct = round(a / 32768 * 100, 1)
                    _legacy._log.appendleft(
                        {
                            "ts": ts,
                            "query": q,
                            "tokens_before": b,
                            "tokens_after": a,
                            "ctx_limit": 32768,
                            "pct": pct,
                            "hits": hits,
                        }
                    )
                    total_before += b
                    total_after += a
                _legacy._stats = {
                    "total_requests": len(demo_queries),
                    "total_saved": max(0, total_before - total_after),
                    "max_tokens_seen": max(e[2] for e in demo_queries),
                    "last_seen": _legacy.datetime.fromtimestamp(now).strftime("%H:%M:%S"),
                    "start_time": _legacy.datetime.fromtimestamp(
                        now - len(demo_queries) * 120
                    ).isoformat(),
                    "cache_hits": 3,
                }
            body = _legacy.json.dumps({"ok": True, "count": len(demo_queries)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/agent/tools":
            from agent_handler import TOOL_DESCRIPTIONS, ALL_TOOLS

            tools_list = []
            for t in ALL_TOOLS:
                tools_list.append(
                    {
                        "name": t.name,
                        "description": t.description,
                        "summary": TOOL_DESCRIPTIONS.get(t.name, ""),
                    }
                )
            body = _legacy.json.dumps({"tools": tools_list}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/api/checkpoints/"):
            from agent_handler import CheckpointManager
            ckpt_mgr = CheckpointManager()
            tid = self.path.split("/api/checkpoints/")[-1]
            if not tid or not ckpt_mgr.exists(tid):
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(_legacy.json.dumps({"error": "task_id not found"}).encode())
                return
            checkpoints = ckpt_mgr.list_all(tid)
            last = checkpoints[-1] if checkpoints else {}
            estimated_tokens = sum(
                len(_legacy.json.dumps(cp.get("tool_input", {})))
                + len(cp.get("tool_output", ""))
                for cp in checkpoints
            )
            body = _legacy.json.dumps({
                "task_id": tid,
                "steps": checkpoints,
                "step_count": len(checkpoints),
                "latest_step": last.get("step_number", 0),
                "goal": last.get("goal", ""),
                "model_used": last.get("model_used", ""),
                "estimated_resume_tokens": estimated_tokens,
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/checkpoints":
            from agent_handler import CheckpointManager
            ckpt_mgr = CheckpointManager()
            ckpt_dir = _legacy.Path(ckpt_mgr.base_dir)
            task_ids = []
            if ckpt_dir.exists():
                for d in sorted(ckpt_dir.iterdir()):
                    if d.is_dir() and ckpt_mgr.exists(d.name):
                        cp = ckpt_mgr.load(d.name)
                        task_ids.append({
                            "task_id": d.name,
                            "steps": ckpt_mgr.latest_step_number(d.name),
                            "goal": cp.get("goal", "") if cp else "",
                            "model_used": cp.get("model_used", "") if cp else "",
                        })
            body = _legacy.json.dumps({"tasks": task_ids}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/ollama-ps":
            upstream = _legacy.get_current_upstream()
            req = _legacy.urllib.request.Request(f"{upstream}/api/ps", method="GET")
            try:
                with _legacy.urllib.request.urlopen(req, timeout=5) as r:
                    raw = _legacy.json.loads(r.read().decode("utf-8"))
                body = _legacy.json.dumps(raw, indent=2).encode("utf-8")
            except Exception as e:
                body = _legacy.json.dumps({"error": str(e)[:200]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/knowledge/"):
            filename = self.path.split("/knowledge/")[-1]
            fpath = (_legacy.KB_DIR / filename).resolve()
            kb_resolved = _legacy.KB_DIR.resolve()
            ext = fpath.suffix.lower()
            if not str(fpath).startswith(str(kb_resolved)) or ext not in _legacy.ALLOWED_EXT:
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b"Forbidden")
                return
            if not fpath.exists():
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"Not found")
                return
            TEXT_EXTS = {".md",".txt",".py",".js",".ts",".html",".css",".csv",".json",".xml",".yaml",".yml",
                         ".go",".rs",".rb",".java",".c",".cpp",".h",".sh",".sql",".log"}
            if ext in TEXT_EXTS:
                raw = fpath.read_text(encoding="utf-8", errors="replace")
                escaped = raw.replace("&","&amp;").replace("<","&lt;").replace(">","&gt;")
                body = self._md_to_html(escaped, filename)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                data = fpath.read_bytes()
                ct = {"pdf":"application/pdf","docx":"application/vnd.openxmlformats-officedocument.wordprocessingml.document","xlsx":"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}.get(ext.lstrip("."), "application/octet-stream")
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Disposition", f'inline; filename="{filename}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            return
        if self.path == "/experiments":
            page = _legacy.make_experiments_page().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
            return
        if self.path == "/settings":
            page = _legacy.make_settings_page().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
            return
        if self.path == "/swarm":
            page = _legacy.make_swarm_page().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
            return
        else:
            page = _legacy.make_dashboard().encode('utf-8', errors='replace')
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.end_headers()
            self.wfile.write(page)

    def _md_to_html(self, text, filename):
        lines = text.split("\n")
        out = []
        in_code_block = False
        in_list = False

        def _inline(s):
            s = s.replace("&amp;", "\x00a").replace("&lt;", "\x00l").replace("&gt;", "\x00g")
            s = _legacy.re.sub(r'`([^`]+)`', r'<code>\1</code>', s)
            s = _legacy.re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', s)
            s = _legacy.re.sub(r'(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)', r'<em>\1</em>', s)
            s = s.replace("\x00a", "&amp;").replace("\x00l", "&lt;").replace("\x00g", "&gt;")
            return s

        for line in lines:
            if line.startswith("```"):
                if in_code_block:
                    out.append("</pre>")
                    in_code_block = False
                else:
                    out.append("<pre>")
                    in_code_block = True
                continue
            if in_code_block:
                out.append(line)
                continue
            if line.startswith("### "):
                if in_list: out.append("</ul>"); in_list = False
                out.append(f"<h3>{line[4:]}</h3>")
            elif line.startswith("## "):
                if in_list: out.append("</ul>"); in_list = False
                out.append(f"<h2>{line[3:]}</h2>")
            elif line.startswith("# "):
                if in_list: out.append("</ul>"); in_list = False
                out.append(f"<h2>{line[2:]}</h2>")
            elif line.strip() == "---":
                if in_list: out.append("</ul>"); in_list = False
                out.append("<hr>")
            elif line.strip().startswith("- "):
                if not in_list: out.append("<ul>"); in_list = True
                out.append(f"<li>{_inline(line.strip()[2:])}</li>")
            elif line.strip() == "":
                if in_list: out.append("</ul>"); in_list = False
                out.append("")
            else:
                if in_list: out.append("</ul>"); in_list = False
                out.append(f"<p>{_inline(line)}</p>")
        if in_list: out.append("</ul>")
        html_body = "\n".join(out)
        return ("<html><head><meta charset='utf-8'>"
                "<style>body{background:#0f172a;color:#e2e8f0;font-family:system-ui;padding:24px;max-width:720px;margin:0 auto;line-height:1.7}"
                "pre{background:#1e293b;padding:12px;border-radius:6px;overflow-x:auto;white-space:pre-wrap;word-wrap:break-word}"
                "code{font-size:13px;background:#1e293b;padding:2px 6px;border-radius:3px}"
                "h1{color:#0ea5e9}h2{color:#38bdf8;border-bottom:1px solid #334155;padding-bottom:4px}h3{color:#7dd3fc}"
                "a{color:#0ea5e9}ul{padding-left:20px}li{margin:4px 0}p{margin:8px 0}"
                "</style>"
                f"<title>{filename}</title></head>"
                f"<body><h1>{filename}</h1><hr>"
                f"{html_body}"
                "<hr><p style='color:#64748b;font-size:12px'><a href='/'>Back to dashboard</a></p></body></html>").encode("utf-8")

    def do_POST(self):
        if _legacy.urllib.parse.urlparse(self.path).path == "/api/jepa/points/delete":
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = _legacy.json.loads(raw.decode("utf-8"))
                ids = [str(x).strip() for x in (payload.get("ids") or []) if str(x).strip()]
                if not ids:
                    self._send_json({"ok": True, "deleted": [], "count": 0}, 200)
                    return
                opener = _legacy.urllib.request.build_opener(_legacy.urllib.request.ProxyHandler({}))
                allowed = _legacy.Path("~/contextcut/artifacts/mm").expanduser().resolve()
                deleted = []
                for pid in ids:
                    try:
                        q_url = f"http://127.0.0.1:6333/collections/contextcut_mm_latent/points/{_legacy.urllib.parse.quote(pid)}"
                        with opener.open(q_url, timeout=10) as resp:
                            pl = (_legacy.json.loads(resp.read().decode()).get("result") or {}).get("payload") or {}
                        ap = (pl.get("artifact_path") or "").strip()
                        if ap:
                            cand = _legacy.Path(ap).expanduser().resolve()
                            if cand.is_relative_to(allowed) and cand.is_file():
                                cand.unlink(missing_ok=True)
                    except Exception:
                        pass
                    del_req = _legacy.urllib.request.Request(
                        "http://127.0.0.1:6333/collections/contextcut_mm_latent/points/delete",
                        data=_legacy.json.dumps({"points": [pid]}).encode(),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with opener.open(del_req, timeout=10) as dresp:
                        dresp.read()
                    deleted.append(pid)
                self._send_json({"ok": True, "deleted": deleted, "count": len(deleted)}, 200)
            except Exception as _del_e:
                self._send_json({"ok": False, "error": str(_del_e)}, 500)
            return
        if _legacy.urllib.parse.urlparse(self.path).path == "/api/jepa/decode-pending":
            try:
                _get = getattr(_legacy, "_get_jepa", None)
                _jepa = _get() if callable(_get) else globals().get("jp")
                if _jepa is None or not hasattr(_jepa, "_decode_with_ollama"):
                    self._send_json({"ok": False, "error": "jepa_decoder_unavailable"}, 503)
                    return
                upstream = (
                    globals().get("UPSTREAM_URL")
                    or globals().get("OLLAMA_URL")
                    or _legacy.os.environ.get("CONTEXTCUT_UPSTREAM")
                    or _legacy.os.environ.get("OLLAMA_HOST")
                    or None
                )
                opener = _legacy.urllib.request.build_opener(_legacy.urllib.request.ProxyHandler({}))
                req = _legacy.urllib.request.Request(
                    "http://127.0.0.1:6333/collections/contextcut_mm_latent/points/scroll",
                    data=_legacy.json.dumps({"limit": 100, "with_payload": True, "with_vector": False}).encode(),
                    headers={"Content-Type": "application/json"},
                )
                with opener.open(req, timeout=15) as resp:
                    raw_pts = _legacy.json.loads(resp.read().decode()).get("result", {}).get("points", [])
                decoded_ids = []
                skipped_no_path = []
                empty_decodes = []
                for pt in raw_pts:
                    pl = pt.get("payload") or {}
                    if pl.get("decoded") and pl.get("decoded_text"):
                        continue
                    pid = str(pt.get("id"))
                    ap = (pl.get("artifact_path") or pl.get("image_path") or "").strip()
                    if not ap or not _legacy.os.path.isfile(ap):
                        skipped_no_path.append({"id": pid, "artifact_path": ap})
                        continue
                    txt = _jepa._decode_with_ollama(ap, upstream=upstream)
                    if isinstance(txt, str) and txt.strip():
                        txt = txt.strip()
                        if hasattr(_jepa, "_qdrant_payload_update"):
                            _jepa._qdrant_payload_update(
                                pid,
                                {"decoded": True, "decoded_text": txt, "decoded_at": _legacy.time.time()},
                            )
                        decoded_ids.append(pid)
                    else:
                        empty_decodes.append(pid)
                self._send_json(
                    {
                        "ok": True,
                        "decoded": decoded_ids,
                        "count": len(decoded_ids),
                        "skipped_no_path": skipped_no_path,
                        "empty_decodes": empty_decodes,
                    },
                    200,
                )
            except Exception as _de:
                self._send_json({"ok": False, "error": str(_de)}, 500)
            return
        if _legacy.urllib.parse.urlparse(self.path).path == "/api/jepa/ingest":
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = _legacy.json.loads(raw.decode("utf-8"))
                data_url = payload.get("data_url") or ""
                fname = payload.get("filename") or "upload.png"
                sid = payload.get("session_id") or ""
                if not data_url:
                    self._send_json({"ok": False, "error": "Missing data_url"}, 400)
                    return
                msgs = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": data_url}}]}]
                _get = getattr(_legacy, "_get_jepa", None)
                _jepa = _get() if callable(_get) else globals().get("jp")
                result = _jepa.process_messages_for_jepa(msgs, session_id=sid) if _jepa is not None else None
                if result is None:
                    self._send_json({"ok": False, "filename": fname, "error": "jepa_unavailable"}, 503)
                    return

                _msgs, report = result if isinstance(result, tuple) and len(result) == 2 else (msgs, result)
                if not isinstance(report, dict) or report.get("error") or int(report.get("errors") or 0) > 0:
                    self._send_json({"ok": False, "filename": fname, "report": report}, 502)
                    return

                if int(report.get("indexed") or 0) <= 0:
                    reason = "filtered_duplicate" if int(report.get("filtered") or 0) > 0 else "not_indexed"
                    self._send_json({"ok": False, "filename": fname, "reason": reason, "report": report}, 409)
                    return

                self._send_json({"ok": True, "filename": fname, "report": report}, 200)
            except Exception as _ie:
                self._send_json({"ok": False, "error": str(_ie)}, 500)
            return
        # (migrated global to _legacy)
        try:
            length = int(self.headers.get("Content-Length", 0))
        except Exception:
            length = 0
        if length < 0 or length > _legacy.MAX_BODY_BYTES:
            resp = _legacy.json.dumps(
                {"error": f"request body too large (max {_legacy.MAX_BODY_BYTES} bytes)"}
            ).encode()
            self.send_response(413)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
            self.close_connection = True
            return
        raw_body = self.rfile.read(length)

        if self.path == "/api/tts/announce":
            self._handle_tts_announce(raw_body)
            return
        if self.path == "/api/tts/speak":
            self._handle_tts_speak(raw_body)
            return

        if self.path.startswith("/api/experiments"):
            self._handle_experiment_post(raw_body)
            return

        if self.path == "/api/schedules":
            self._handle_schedules_post(raw_body)
            return
        if self.path == "/api/webhooks/trigger":
            self._handle_webhook_trigger(raw_body)
            return

        # ── Settings endpoints ──
        if self.path == "/api/settings/provider":
            try:
                body = _legacy.json.loads(raw_body)
                # (migrated global to _legacy)
                _legacy._provider_name = body.get("provider", "Ollama")
                _legacy._custom_base_url = _legacy.normalize_custom_base(body.get("custom_url", ""))
                incoming_key = body.get("api_key", "").strip()
                ollama_url = body.get("ollama_url", "").strip()
                diffusion_worker_url = body.get("diffusion_worker_url", "").strip()
                tts_base_url = body.get("tts_base_url", "").strip()
                tts_api_key = body.get("tts_api_key", "").strip()
                tts_voice = body.get("tts_default_voice", "").strip()
                tts_format = body.get("tts_format", "").strip()
                _legacy._free_only = body.get("free_only", False)
                _legacy._local_only = body.get("local_only", False)
                incoming_model = str(body.get("model") or "").strip()
                if incoming_model:
                    _legacy._selected_model = incoming_model
                if diffusion_worker_url:
                    _legacy.DIFFUSION_WORKER_URL = diffusion_worker_url
                if "diffusion_enabled" in body:
                    _legacy.DIFFUSION_ENABLED = bool(body["diffusion_enabled"])
                _legacy.diffusion_client.configure(_legacy.DIFFUSION_WORKER_URL, _legacy.DIFFUSION_ENABLED)
                if tts_base_url:
                    _legacy.TTS_BASE_URL = tts_base_url
                if tts_api_key:
                    _legacy.TTS_API_KEY = tts_api_key
                if tts_voice:
                    _legacy.TTS_DEFAULT_VOICE = tts_voice
                if tts_format:
                    _legacy.TTS_FORMAT = tts_format
                if "tts_enabled" in body:
                    _legacy.TTS_ENABLED = bool(body["tts_enabled"])
                _legacy.tts_client.configure(
                    base_url=_legacy.TTS_BASE_URL,
                    api_key=_legacy.TTS_API_KEY,
                    voice=_legacy.TTS_DEFAULT_VOICE,
                    response_format=_legacy.TTS_FORMAT,
                    enabled=_legacy.TTS_ENABLED,
                )

                # If frontend sent masked value, keep server-side key
                if incoming_key and incoming_key != "••••••••••••••••":
                    _legacy._api_key = incoming_key

                if _legacy._provider_name == "Ollama" and ollama_url:
                    _legacy._ollama_url = ollama_url

                # Save securely to disk
                _legacy.CredentialManager.save("provider", _legacy._provider_name)
                _legacy.CredentialManager.save("custom_url", _legacy._custom_base_url)
                _legacy.CredentialManager.save("ollama_url", ollama_url)
                _legacy.CredentialManager.save("diffusion_worker_url", _legacy.DIFFUSION_WORKER_URL)
                _legacy.CredentialManager.save("diffusion_enabled", _legacy.DIFFUSION_ENABLED)
                _legacy.CredentialManager.save("tts_base_url", _legacy.TTS_BASE_URL)
                _legacy.CredentialManager.save("tts_api_key", _legacy.TTS_API_KEY)
                _legacy.CredentialManager.save("tts_default_voice", _legacy.TTS_DEFAULT_VOICE)
                _legacy.CredentialManager.save("tts_format", _legacy.TTS_FORMAT)
                _legacy.CredentialManager.save("tts_enabled", _legacy.TTS_ENABLED)
                _legacy.CredentialManager.save("free_only", _legacy._free_only)
                _legacy.CredentialManager.save("local_only", _legacy._local_only)
                _legacy.CredentialManager.save("model", _legacy._selected_model)
                if _legacy._api_key:
                    _legacy.CredentialManager.save("api_key", _legacy._api_key)

                upstream_now = _legacy.get_current_upstream()
                local_lan_now = _legacy.is_local_lan_upstream(upstream_now)
                is_cloud = _legacy.is_cloud_provider(_legacy._provider_name, upstream_now)
                print(
                    f"[contextcut] Provider switched to {_legacy._provider_name} | upstream: {upstream_now}"
                )
                switch_label = (
                    f"⚠ Provider switched to ☁ {_legacy._provider_name}"
                    if is_cloud
                    else f"✓ Provider switched to {_legacy._provider_name} ({'local/LAN' if local_lan_now else 'local'})"
                )
                _legacy._log.appendleft(
                    {
                        "ts": _legacy.datetime.now().strftime("%H:%M:%S"),
                        "query": switch_label,
                        "tokens_before": "—",
                        "tokens_after": "—",
                        "pct": 0,
                        "hits": [],
                        "type": "provider_switch",
                        "is_cloud": is_cloud,
                    }
                )
                resp = _legacy.json.dumps(
                    {"ok": True, "upstream": _legacy.get_current_upstream(), "has_key": bool(_legacy._api_key)}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                err = _legacy.json.dumps(
                    {"error": str(e).encode("ascii", errors="replace").decode("ascii")}
                ).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
            return

        if self.path == "/api/settings/models":
            try:
                body = _legacy.json.loads(raw_body)
                provider = body.get("provider", "Ollama")
                api_key = body.get("api_key", "").strip()
                custom_url = body.get("custom_url", "").strip()
                ollama_url = body.get("ollama_url", "").strip()
                free_only = body.get("free_only", False)
                local_only = body.get("local_only", False)

                # If frontend sent masked value, use server-side stored key
                if not api_key or api_key == "••••••••••••••••":
                    api_key = _legacy._api_key

                if provider == "Ollama":
                    # Ollama uses /api/tags, NOT /v1/models
                    base = (
                        ollama_url
                        if ollama_url
                        else (_legacy._ollama_url or _legacy.UPSTREAM or "http://localhost:11434")
                    )
                    req = _legacy.urllib.request.Request(f"{base}/api/tags", method="GET")
                    with _legacy.urllib.request.urlopen(req, timeout=5) as r:
                        data = _legacy.json.loads(r.read().decode("utf-8"))
                        models = sorted(
                            [
                                m["name"]
                                for m in data.get("models", [])
                                if not (local_only and "cloud" in m["name"].lower())
                            ]
                        )
                elif provider == "Custom" and custom_url:
                    base = _legacy.normalize_custom_base(custom_url)
                    req = _legacy.urllib.request.Request(f"{base}/v1/models", method="GET")
                    if api_key:
                        req.add_header("Authorization", f"Bearer {api_key}")
                    req.add_header("Accept", "application/json")
                    with _legacy.urllib.request.urlopen(req, timeout=15) as r:
                        raw = r.read()
                        if r.headers.get("Content-Encoding") == "gzip":
                            import gzip

                            raw = gzip.decompress(raw)
                        data = _legacy.json.loads(raw.decode("utf-8"))
                        models = sorted(
                            [m.get("id", str(m)) for m in data.get("data", [])]
                        )
                else:
                    base = _legacy.PROVIDERS.get(provider, {}).get("url", "")
                    url = f"{base}/v1/models"
                    req = _legacy.urllib.request.Request(url, method="GET")
                    if api_key:
                        req.add_header("Authorization", f"Bearer {api_key}")
                    req.add_header("Accept", "application/json")
                    with _legacy.urllib.request.urlopen(req, timeout=15) as r:
                        raw = r.read()
                        if r.headers.get("Content-Encoding") == "gzip":
                            import gzip

                            raw = gzip.decompress(raw)
                        data = _legacy.json.loads(raw.decode("utf-8"))
                        if free_only:

                            def is_free(m):
                                p = m.get("pricing", {})
                                return (
                                    p.get("prompt", "0") == "0"
                                    and p.get("completion", "0") == "0"
                                )

                            models = sorted(
                                [
                                    m.get("id", str(m))
                                    for m in data.get("data", [])
                                    if is_free(m)
                                ]
                            )
                        else:
                            models = sorted(
                                [m.get("id", str(m)) for m in data.get("data", [])]
                            )

                if _legacy.DIFFUSION_ENABLED:
                    known = set(models)
                    models.extend(
                        name for name in _legacy.diffusion_model_names() if name not in known
                    )

                # Ensure ASCII-safe response
                resp = _legacy.json.dumps({"models": models, "model": _legacy._selected_model}, ensure_ascii=True).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except (ConnectionRefusedError, OSError) as e:
                err_msg = "Connection refused - is the service running?"
                resp = _legacy.json.dumps(
                    {"models": [], "error": err_msg}, ensure_ascii=True
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except _legacy.urllib.error.HTTPError as e:
                raw_err = e.read()
                err_text = raw_err.decode("utf-8", errors="replace")[:200]
                err_text = err_text.encode("ascii", errors="replace").decode("ascii")
                err_msg = "HTTP %d: %s" % (e.code, err_text)
                resp = _legacy.json.dumps(
                    {"models": [], "error": err_msg}, ensure_ascii=True
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                err_msg = str(e)[:200].encode("ascii", errors="replace").decode("ascii")
                resp = _legacy.json.dumps(
                    {"models": [], "error": err_msg}, ensure_ascii=True
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return

        # ── Settings endpoint: update global MIN_SCORE / TOP_K live ──
        if self.path == "/api/settings":
            try:
                body = _legacy.json.loads(raw_body)
                if "model" in body:
                    incoming_model = str(body.get("model") or "").strip()
                    if incoming_model and incoming_model != _legacy._selected_model:
                        _legacy._selected_model = incoming_model
                        _legacy.CredentialManager.save("model", _legacy._selected_model)
                        print(f"[contextcut] Model updated live: {_legacy._selected_model}")
                    resp = _legacy.json.dumps({"ok": True, "model": _legacy._selected_model}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                if "min_score" in body:
                    # (migrated global to _legacy)
                    with _legacy._lock:
                        _legacy.MIN_SCORE = float(body["min_score"])
                    print(f"[contextcut] Min score updated live: {_legacy.MIN_SCORE}")
                    resp = _legacy.json.dumps({"ok": True, "min_score": _legacy.MIN_SCORE}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                if "top_k" in body:
                    # (migrated global to _legacy)
                    with _legacy._lock:
                        _legacy.TOP_K = int(body["top_k"])
                    print(f"[contextcut] Top-K updated live: {_legacy.TOP_K}")
                    resp = _legacy.json.dumps({"ok": True, "top_k": _legacy.TOP_K}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                if "agent_timeout" in body:
                    # (migrated global to _legacy)
                    try:
                        secs = int(float(body["agent_timeout"]))
                    except (TypeError, ValueError):
                        raise ValueError("agent_timeout must be a number")
                    secs = max(30, min(7200, secs))
                    with _legacy._lock:
                        _legacy.AGENT_TIMEOUT = secs
                        _legacy.CLIENT_TIMEOUT_MS = secs * 1000
                    _legacy.os.environ["CONTEXTCUT_AGENT_TIMEOUT"] = str(secs)
                    _legacy.os.environ["CONTEXTCUT_CLIENT_TIMEOUT"] = str(secs)
                    _legacy._persist_env_key("CONTEXTCUT_AGENT_TIMEOUT", str(secs))
                    _legacy._persist_env_key("CONTEXTCUT_CLIENT_TIMEOUT", str(secs))
                    print(f"[contextcut] Agent timeout updated live: {_legacy.AGENT_TIMEOUT}s")
                    resp = _legacy.json.dumps({
                        "ok": True,
                        "agent_timeout": _legacy.AGENT_TIMEOUT,
                        "client_timeout_ms": _legacy.CLIENT_TIMEOUT_MS,
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                if "workspace" in body:
                    # (migrated global to _legacy)
                    raw_workspace = str(body.get("workspace") or "").strip()
                    if not raw_workspace:
                        raise ValueError("workspace is required")
                    try:
                        workspace_path = _legacy.Path(raw_workspace).expanduser().resolve()
                    except OSError as exc:
                        raise ValueError(f"invalid workspace: {exc}")
                    if not workspace_path.is_dir():
                        raise ValueError(
                            f"workspace is not a directory: {workspace_path}"
                        )
                    with _legacy._lock:
                        _legacy.AGENT_WORKSPACE = str(workspace_path)
                        _legacy.OPENCODE_WORKSPACE = str(workspace_path)
                    _legacy.os.environ["CONTEXTCUT_AGENT_WORKSPACE"] = str(workspace_path)
                    _legacy.os.environ["CONTEXTCUT_OPENCODE_WORKSPACE"] = str(workspace_path)
                    _legacy._persist_env_key(
                        "CONTEXTCUT_AGENT_WORKSPACE", str(workspace_path)
                    )
                    _legacy._persist_env_key(
                        "CONTEXTCUT_OPENCODE_WORKSPACE", str(workspace_path)
                    )
                    try:
                        import agent_handler as _agent_handler

                        _agent_handler.set_agent_workspace(str(workspace_path))
                    except Exception as exc:
                        print(
                            f"[contextcut] Agent workspace update warning: {exc}",
                            flush=True,
                        )
                    print(
                        f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Settings] "
                        f"Workspace = {workspace_path}",
                        flush=True,
                    )
                    resp = _legacy.json.dumps({
                        "ok": True,
                        "workspace": str(workspace_path),
                        "agent_workspace": str(workspace_path),
                        "opencode_workspace": str(workspace_path),
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                if (
                    "use_opencode" in body
                    or "opencode_cache" in body
                    or "opencode_auto" in body
                ):
                    # (migrated global to _legacy)
                    if "use_opencode" in body:
                        val = body.get("use_opencode")
                        _legacy.USE_OPENCODE = (
                            val
                            if isinstance(val, bool)
                            else str(val).strip().lower() in ("1", "true", "yes", "on")
                        )
                        _legacy.os.environ["CONTEXTCUT_USE_OPENCODE"] = (
                            "1" if _legacy.USE_OPENCODE else "0"
                        )
                        _legacy._persist_env_key(
                            "CONTEXTCUT_USE_OPENCODE",
                            "1" if _legacy.USE_OPENCODE else "0",
                        )
                    if "opencode_cache" in body:
                        val = body.get("opencode_cache")
                        _legacy.OPENCODE_CACHE = (
                            val
                            if isinstance(val, bool)
                            else str(val).strip().lower() in ("1", "true", "yes", "on")
                        )
                        _legacy.os.environ["CONTEXTCUT_OPENCODE_CACHE"] = (
                            "1" if _legacy.OPENCODE_CACHE else "0"
                        )
                        _legacy._persist_env_key(
                            "CONTEXTCUT_OPENCODE_CACHE",
                            "1" if _legacy.OPENCODE_CACHE else "0",
                        )
                    if "opencode_auto" in body:
                        val = body.get("opencode_auto")
                        _legacy.OPENCODE_AUTO = (
                            val
                            if isinstance(val, bool)
                            else str(val).strip().lower() in ("1", "true", "yes", "on")
                        )
                        _legacy.os.environ["CONTEXTCUT_OPENCODE_AUTO"] = (
                            "1" if _legacy.OPENCODE_AUTO else "0"
                        )
                        _legacy._persist_env_key(
                            "CONTEXTCUT_OPENCODE_AUTO",
                            "1" if _legacy.OPENCODE_AUTO else "0",
                        )
                    print(
                        f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Settings] "
                        f"OpenCode use={_legacy.USE_OPENCODE} cache={_legacy.OPENCODE_CACHE} "
                        f"auto={_legacy.OPENCODE_AUTO} workspace={_legacy.OPENCODE_WORKSPACE}",
                        flush=True,
                    )
                    resp = _legacy.json.dumps({
                        "ok": True,
                        "use_opencode": _legacy.USE_OPENCODE,
                        "opencode_cache": _legacy.OPENCODE_CACHE,
                        "opencode_auto": _legacy.OPENCODE_AUTO,
                        "workspace": _legacy.OPENCODE_WORKSPACE,
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                if "hybrid" in body:
                    val = body.get("hybrid")
                    if isinstance(val, bool):
                        _legacy.os.environ["CONTEXTCUT_HYBRID"] = "1" if val else "0"
                    else:
                        _legacy.os.environ["CONTEXTCUT_HYBRID"] = "1" if str(val).strip().lower() in ("1","true","yes","on") else "0"
                    print(f"[contextcut] Hybrid search set to {_legacy.os.environ.get('CONTEXTCUT_HYBRID')}")
                    resp = _legacy.json.dumps({"ok": True, "hybrid": _legacy.os.environ.get("CONTEXTCUT_HYBRID") == "1"}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                if "typesafe" in body:
                    val = body.get("typesafe")
                    enable = val if isinstance(val, bool) else str(val).strip().lower() in ("1", "true", "yes", "on")
                    key_present = bool(_legacy.os.environ.get("TYPESAFE_API_KEY", "").strip())
                    if enable and not key_present:
                        resp = _legacy.json.dumps({
                            "ok": False,
                            "error": "TYPESAFE_API_KEY not set in .env",
                            "typesafe": False,
                            "key_present": False,
                        }).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(resp)))
                        self.end_headers()
                        self.wfile.write(resp)
                        return
                    backend = "typesafe" if enable else "llm"
                    _legacy.os.environ["CONTEXTCUT_SCAN_BACKEND"] = backend
                    _legacy._persist_env_key("CONTEXTCUT_SCAN_BACKEND", backend)
                    print(f"[contextcut] Scan backend set to {backend} (typesafe requested={enable})")
                    resp = _legacy.json.dumps({
                        "ok": True,
                        "typesafe": enable,
                        "backend": backend,
                        "key_present": key_present,
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
            except Exception as e:
                err = _legacy.json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        # ── Embed model config ──
        if self.path == "/api/embed/config":
            try:
                body = _legacy.json.loads(raw_body)
                # (migrated global to _legacy)
                proposed_mode = body.get("mode", "voyage")

                if proposed_mode == "voyage" and not _legacy._VOYAGE_AVAILABLE:
                    print(
                        "[contextcut] voyageai not installed — attempting auto-install..."
                    )
                    import subprocess

                    pip_path = str(_legacy.Path(_legacy.sys.executable).parent / "pip")
                    result = subprocess.run(
                        [pip_path, "install", "voyageai", "-q"],
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                    if result.returncode == 0:
                        import importlib

                        _legacy._voyage_mod = importlib.import_module("voyageai")
                        globals()["_voyage_mod"] = _legacy._voyage_mod
                        _legacy._VOYAGE_AVAILABLE = True
                        print("[contextcut] voyageai installed successfully")
                    else:
                        raise RuntimeError(f"pip install failed: {result.stderr[:200]}")

                old_mode = _legacy._EMBED_MODE
                old_model = _legacy._LOCAL_EMBED
                _legacy._EMBED_MODE = proposed_mode
                incoming_key = body.get("voyage_key", "").strip()
                if incoming_key and incoming_key != "••••••••••••••••":
                    _legacy._VK = incoming_key
                _legacy._LOCAL_EMBED = body.get("ollama_model", "").strip()

                _legacy.CredentialManager.save("embed_mode", _legacy._EMBED_MODE)
                if _legacy._VK:
                    _legacy.CredentialManager.save("voyage_key", _legacy._VK)
                if _legacy._LOCAL_EMBED:
                    _legacy.CredentialManager.save("embed_model", _legacy._LOCAL_EMBED)

                # Also update .env so ingest.py picks up the change on restart
                try:
                    env_path = _legacy.Path(__file__).resolve().parent.parent / ".env"
                    env_lines = {}
                    if env_path.exists():
                        for line in env_path.read_text().splitlines():
                            if "=" in line and not line.startswith("#"):
                                k, v = line.split("=", 1)
                                env_lines[k.strip()] = v.strip()
                    env_lines["CONTEXTCUT_EMBED_MODE"] = _legacy._EMBED_MODE
                    if _legacy._EMBED_MODE == "ollama":
                        env_lines["CONTEXTCUT_EMBED_MODEL"] = _legacy._LOCAL_EMBED
                    elif "CONTEXTCUT_EMBED_MODEL" in env_lines:
                        del env_lines["CONTEXTCUT_EMBED_MODEL"]
                    if _legacy._VK:
                        env_lines["VOYAGE_API_KEY"] = _legacy._VK
                    with open(env_path, "w") as f:
                        for k, v in env_lines.items():
                            f.write(f"{k}={v}\n")
                except Exception as e:
                    print(f"[contextcut] .env update warning: {e}")

                # Recreate collection whenever embed mode/model changes (different dimensions = mixed embedding spaces = broken retrieval)
                if old_mode != _legacy._EMBED_MODE or old_model != _legacy._LOCAL_EMBED:
                    try:
                        expected_dim = _legacy._get_embed_dim(_legacy._LOCAL_EMBED)
                        qclient = _legacy.QdrantClient(host=_legacy.QDRANT_HOST, port=_legacy.QDRANT_PORT)
                        qclient.delete_collection(_legacy.COLLECTION)
                        _legacy.time.sleep(2)
                        qclient.create_collection(
                            collection_name=_legacy.COLLECTION,
                            vectors_config=_legacy.VectorParams(
                                size=expected_dim, distance=_legacy.Distance.COSINE
                            ),
                        )
                        print(
                            f"[contextcut] Collection recreated with dim={expected_dim}"
                        )
                        # Auto trigger re-ingest
                        print(
                            f"[contextcut] Triggering re-ingest with new embedding config..."
                        )
                        try:
                            import subprocess

                            ingest_path = _legacy.Path(__file__).resolve().parent.parent / "ingest.py"
                            if ingest_path.exists():
                                env = _legacy.os.environ.copy()
                                env["CONTEXTCUT_EMBED_MODE"] = _legacy._EMBED_MODE
                                if _legacy._EMBED_MODE == "voyage" and _legacy._VK:
                                    env["VOYAGE_API_KEY"] = _legacy._VK
                                if _legacy._EMBED_MODE == "ollama" and _legacy._LOCAL_EMBED:
                                    env["CONTEXTCUT_EMBED_MODEL"] = _legacy._LOCAL_EMBED
                                env["CONTEXTCUT_QDRANT_HOST"] = _legacy.QDRANT_HOST
                                env["CONTEXTCUT_QDRANT_PORT"] = str(_legacy.QDRANT_PORT)
                                env["CONTEXTCUT_KB_DIR"] = str(_legacy.KB_DIR)
                                env["CONTEXTCUT_COLLECTION"] = _legacy.COLLECTION
                                result = subprocess.run(
                                    [_legacy.sys.executable, str(ingest_path)],
                                    env=env,
                                    capture_output=True,
                                    text=True,
                                    timeout=300,
                                )
                                for line in result.stdout.strip().split("\n"):
                                    print(f"  [re-ingest] {line}")
                                if result.stderr.strip():
                                    for line in result.stderr.strip().split("\n"):
                                        print(f"  [re-ingest:err] {line}")
                            else:
                                print(
                                    f"[contextcut] ingest.py not found at {ingest_path}"
                                )
                        except subprocess.TimeoutExpired:
                            print(f"[contextcut] Re-ingest timed out after 5 minutes")
                        except Exception as e:
                            print(f"[contextcut] Re-ingest error: {e}")
                    except Exception as e:
                        print(f"[contextcut] Dimension check warning: {e}")

                print(
                    f"[contextcut] Embed mode: {_legacy._EMBED_MODE} | model: {_legacy._LOCAL_EMBED or 'voyage-3'}"
                )
                resp = _legacy.json.dumps({"ok": True, "mode": _legacy._EMBED_MODE}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                err = _legacy.json.dumps(
                    {"error": str(e).encode("ascii", errors="replace").decode("ascii")}
                ).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        # ── Re-ingest endpoint ──
        if self.path == "/api/embed/reingest":
            try:
                import subprocess

                ingest_path = _legacy.Path(__file__).resolve().parent.parent / "ingest.py"
                if not ingest_path.exists():
                    raise FileNotFoundError(f"ingest.py not found at {ingest_path}")

                env = _legacy.os.environ.copy()
                env["CONTEXTCUT_EMBED_MODE"] = _legacy._EMBED_MODE
                if _legacy._EMBED_MODE == "voyage" and _legacy._VK:
                    env["VOYAGE_API_KEY"] = _legacy._VK
                if _legacy._EMBED_MODE == "ollama" and _legacy._LOCAL_EMBED:
                    env["CONTEXTCUT_EMBED_MODEL"] = _legacy._LOCAL_EMBED
                env["CONTEXTCUT_QDRANT_HOST"] = _legacy.QDRANT_HOST
                env["CONTEXTCUT_QDRANT_PORT"] = str(_legacy.QDRANT_PORT)
                env["CONTEXTCUT_KB_DIR"] = str(_legacy.KB_DIR)
                env["CONTEXTCUT_COLLECTION"] = _legacy.COLLECTION
                env["CONTEXTCUT_UPSTREAM"] = _legacy.UPSTREAM

                result = subprocess.run(
                    [_legacy.sys.executable, str(ingest_path)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                lines = (
                    result.stdout.strip().split("\n") if result.stdout.strip() else []
                )
                tts_audio_url = None
                if _legacy.TTS_ENABLED:
                    try:
                        tts_audio_url = _legacy.tts_client.save_speech(
                            "[david] Knowledge ingestion complete. "
                            f"[noa] {len(lines)} status lines reported.",
                            filename="ingest-complete.wav",
                        )["url"]
                    except Exception as tts_exc:
                        print(f"[tts] ingestion alert skipped: {tts_exc}", flush=True)
                resp = _legacy.json.dumps(
                    {
                        "ok": True,
                        "output": lines[-10:] if lines else ["No output"],
                        "tts_audio_url": tts_audio_url,
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except subprocess.TimeoutExpired:
                err = _legacy.json.dumps({"error": "Ingest timed out after 5 minutes"}).encode()
                self.send_response(504)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return
            except Exception as e:
                err = _legacy.json.dumps(
                    {"error": str(e).encode("ascii", errors="replace").decode("ascii")}
                ).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        # ── Knowledge: save file ──
        if self.path == "/api/knowledge/save":
            try:
                body = _legacy.json.loads(raw_body)
                fp = body.get("path", "")
                content = body.get("content", "")
                fpath = _legacy.Path(fp)
                if (
                    not fpath.suffix.lower() in _legacy.ALLOWED_EXT
                    or not fpath.resolve()
                    .absolute()
                    .as_posix()
                    .startswith(_legacy.KB_DIR.resolve().absolute().as_posix())
                ):
                    resp = _legacy.json.dumps({"error": "Forbidden"}).encode()
                    self.send_response(403)
                elif fpath.suffix.lower() in (".pdf", ".docx", ".xlsx"):
                    resp = _legacy.json.dumps({"error": "Cannot edit binary files"}).encode()
                    self.send_response(400)
                else:
                    fpath.write_text(content, encoding="utf-8")
                    print(f"[contextcut] File saved: {fpath.name}")
                    resp = _legacy.json.dumps({"ok": True}).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                err = _legacy.json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        # ── Knowledge: glossary save ──
        if self.path == "/api/knowledge/glossary":
            try:
                body = _legacy.json.loads(raw_body)
                if not _legacy._glossary_valid(body):
                    resp = _legacy.json.dumps(
                        {"error": "glossary must be an object mapping terms to lists of strings"}
                    ).encode()
                    self.send_response(400)
                else:
                    _legacy.save_glossary(body)
                    print(f"[contextcut] Glossary saved ({len(body)} entries)")
                    resp = _legacy.json.dumps({"ok": True}).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                err = _legacy.json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        # ── Knowledge: curations save ──
        if self.path == "/api/knowledge/curations":
            try:
                body = _legacy.json.loads(raw_body)
                if not _legacy._curations_valid(body):
                    resp = _legacy.json.dumps(
                        {"error": "curations must be a dict with domains, pinned, excluded, and authority"}
                    ).encode()
                    self.send_response(400)
                else:
                    _legacy.save_curations(body)
                    print(f"[contextcut] Curations saved ({len(body)} entries)")
                    resp = _legacy.json.dumps({"ok": True, "curations": body}).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                err = _legacy.json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        # ── Knowledge: upload new file ──
        if self.path == "/api/knowledge/upload":
            try:
                body = _legacy.json.loads(raw_body)
                name = body.get("name", "").strip()
                ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
                if ext not in _legacy.ALLOWED_EXT:
                    resp = _legacy.json.dumps({"error": "File type not supported"}).encode()
                    self.send_response(400)
                elif "/" in name or "\\" in name:
                    resp = _legacy.json.dumps({"error": "Invalid filename"}).encode()
                    self.send_response(400)
                else:
                    fpath = _legacy.KB_DIR / name
                    content_b64 = body.get("content_b64", "")
                    content = body.get("content", "")
                    if content_b64:
                        import base64

                        raw_bytes = base64.b64decode(content_b64)
                        if len(raw_bytes) > 10 * 1024 * 1024:
                            resp = _legacy.json.dumps(
                                {"error": "Too large (max 10MB)"}
                            ).encode()
                            self.send_response(400)
                        else:
                            fpath.write_bytes(raw_bytes)
                            print(f"[contextcut] File created: {fpath.name}")
                            resp = _legacy.json.dumps({"ok": True, "path": str(fpath)}).encode()
                            self.send_response(200)
                    else:
                        if len(content) > 10 * 1024 * 1024:
                            resp = _legacy.json.dumps(
                                {"error": "Too large (max 10MB)"}
                            ).encode()
                            self.send_response(400)
                        else:
                            fpath.write_text(content, encoding="utf-8")
                            print(f"[contextcut] File created: {fpath.name}")
                            resp = _legacy.json.dumps({"ok": True, "path": str(fpath)}).encode()
                            self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                err = _legacy.json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        # ── Knowledge: delete file + Qdrant vector ──
        if self.path == "/api/knowledge/delete":
            try:
                body = _legacy.json.loads(raw_body)
                fp = body.get("path", "")
                fpath = _legacy.Path(fp)
                if (
                    not fpath.suffix.lower() in _legacy.ALLOWED_EXT
                    or not fpath.resolve()
                    .absolute()
                    .as_posix()
                    .startswith(_legacy.KB_DIR.resolve().absolute().as_posix())
                ):
                    resp = _legacy.json.dumps({"error": "Forbidden"}).encode()
                    self.send_response(403)
                elif not fpath.exists():
                    resp = _legacy.json.dumps({"error": "Not found"}).encode()
                    self.send_response(404)
                else:
                    _legacy._remove_qdrant_point(fpath)
                    fpath.unlink()
                    print(f"[contextcut] File deleted: {fpath.name}")
                    resp = _legacy.json.dumps({"ok": True}).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                err = _legacy.json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        # ── Agent endpoints ──
        if self.path == "/api/inbox":
            self._handle_inbox_post(raw_body)
            return

        # Proactive watches
        if _legacy.urllib.parse.urlparse(self.path).path == "/api/watches":
            try:
                body = _legacy.json.loads(raw_body) if raw_body else {}
                from proactive_daemon import create_watch
                watch = create_watch(body)
                self._send_json({"ok": True, "watch": watch})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:300]}, 400)
            return
        if _legacy.urllib.parse.urlparse(self.path).path.startswith("/api/watches/"):
            self._send_json({"ok": False, "error": "use DELETE"}, 405)
            return
        if _legacy.urllib.parse.urlparse(self.path).path == "/api/alerts/read":
            try:
                from proactive_daemon import mark_alerts_read
                n = mark_alerts_read()
                self._send_json({"ok": True, "marked_read": int(n)})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:300]}, 500)
            return
        if _legacy.urllib.parse.urlparse(self.path).path == "/api/alerts/delete":
            try:
                body = _legacy.json.loads(raw_body) if raw_body else {}
                ids = [int(i) for i in body.get("ids", [])]
                from proactive_daemon import delete_alerts
                n = delete_alerts(ids)
                self._send_json({"ok": True, "deleted": int(n)})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:300]}, 500)
            return
        if _legacy.urllib.parse.urlparse(self.path).path == "/api/preferences":
            try:
                body = _legacy.json.loads(raw_body) if raw_body else {}
                rule_text = str(body.get("rule_text") or "").strip()
                if not rule_text:
                    raise ValueError("rule_text is required")
                category = str(body.get("category") or "style").strip() or "style"
                confidence = float(body.get("confidence", 1.0))
                from context_mode_store import ContextModeStore
                with ContextModeStore("default") as _ps:
                    pref = _ps.add_preference(rule_text, category=category, source="explicit", confidence=confidence)
                self._send_json({"ok": True, "preference": pref})
            except ValueError as e:
                self._send_json({"ok": False, "error": str(e)[:300]}, 400)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:300]}, 500)
            return
        if _legacy.urllib.parse.urlparse(self.path).path == "/api/router/config":
            try:
                body = _legacy.json.loads(raw_body) if raw_body else {}
                # (migrated global to _legacy)
                if "enabled" in body:
                    _legacy.FAST_ROUTER_ENABLED = bool(body.get("enabled"))
                    _legacy.os.environ["CONTEXTCUT_FAST_ROUTER_ENABLED"] = "true" if _legacy.FAST_ROUTER_ENABLED else "false"
                    _legacy._persist_env_key("CONTEXTCUT_FAST_ROUTER_ENABLED", "true" if _legacy.FAST_ROUTER_ENABLED else "false")
                if "fast_model" in body:
                    _legacy.FAST_MODEL = str(body.get("fast_model") or "").strip()
                    _legacy.os.environ["CONTEXTCUT_FAST_MODEL"] = _legacy.FAST_MODEL
                    _legacy._persist_env_key("CONTEXTCUT_FAST_MODEL", _legacy.FAST_MODEL)
                if "fast_max_tokens" in body:
                    _legacy.FAST_MAX_TOKENS = max(1, min(32768, int(body.get("fast_max_tokens") or _legacy.FAST_MAX_TOKENS)))
                    _legacy.os.environ["CONTEXTCUT_FAST_MAX_TOKENS"] = str(_legacy.FAST_MAX_TOKENS)
                    _legacy._persist_env_key("CONTEXTCUT_FAST_MAX_TOKENS", str(_legacy.FAST_MAX_TOKENS))
                self._send_json({
                    "ok": True,
                    "enabled": bool(_legacy.FAST_ROUTER_ENABLED),
                    "fast_model": _legacy.FAST_MODEL,
                    "fast_max_tokens": int(_legacy.FAST_MAX_TOKENS),
                    "fast_routed": int(_legacy._ROUTE_STATS.get("fast_routed", 0)),
                    "deep_routed": int(_legacy._ROUTE_STATS.get("deep_routed", 0)),
                    "last_route_reason": str(_legacy._ROUTE_STATS.get("last_route_reason", "")),
                })
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:300]}, 400)
            return

        # HITL approvals resolve
        if _legacy.urllib.parse.urlparse(self.path).path.startswith("/api/approvals/") and _legacy.urllib.parse.urlparse(self.path).path.endswith("/resolve"):
            try:
                approval_id = int(_legacy.urllib.parse.urlparse(self.path).path.split("/")[-2])
                body = _legacy.json.loads(raw_body) if raw_body else {}
                decision = str(body.get("decision","")).strip().lower()
                note = str(body.get("note","") or "")
                if decision not in ("approve","reject"):
                    raise ValueError("decision must be approve or reject")
                status = "approved" if decision == "approve" else "rejected"
                db = _legacy._get_db()
                try:
                    db.execute("UPDATE hitl_approvals SET status=?, resolved_at=?, note=? WHERE id=?",
                               (status, _legacy.time.time(), note, approval_id))
                    db.commit()
                    row = db.execute("SELECT * FROM hitl_approvals WHERE id=?", (approval_id,)).fetchone()
                    cols = [d[1] for d in db.execute("PRAGMA table_info(hitl_approvals)").fetchall()]
                finally:
                    db.close()
                item = dict(zip(cols, row)) if row else None
                self._send_json({"ok": True, "approval": item, "id": approval_id, "status": status, "decision": decision})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)[:300]}, 400)
            return

        if self.path == "/api/agent/approve":
            try:
                body = _legacy.json.loads(raw_body)
                task_id = str(body.get("task_id", "")).strip()
                approval_id = str(body.get("approval_id", "")).strip()
                decisions = body.get("decisions")
                if not task_id or not isinstance(decisions, list):
                    raise ValueError("task_id and decisions[] are required")
                gate = None
                stale = False
                with _legacy._APPROVALS_LOCK:
                    gate = _legacy._APPROVALS.get(task_id)
                    if gate:
                        gate_id = str(gate.get("approval_id", "") or "")
                        if approval_id and gate_id and approval_id != gate_id:
                            stale = True
                        else:
                            # Guardrail: len(decisions) must match len(actions) in the pending gate
                            actions = gate.get("actions")
                            if actions is not None and len(decisions) != len(actions):
                                raise ValueError(
                                    f"len(decisions)={len(decisions)} must equal len(actions)={len(actions)}"
                                )
                            gate["decisions"] = decisions
                            gate["event"].set()
                if stale:
                    print(
                        f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Approval] stale "
                        f"task={task_id[:8]} id={approval_id[:8]}",
                        flush=True,
                    )
                    resp = _legacy.json.dumps(
                        {"ok": False, "error": "approval expired or superseded"}
                    ).encode()
                    self.send_response(409)
                elif not gate:
                    resp = _legacy.json.dumps(
                        {"ok": False, "error": "no pending approval for task_id"}
                    ).encode()
                    self.send_response(404)
                else:
                    resp = _legacy.json.dumps({"ok": True}).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
            except Exception as e:
                err = _legacy.json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
            return

        if self.path == "/api/agent/shell-mode":
            try:
                body = _legacy.json.loads(raw_body)
                sid = body.get("session_id", _legacy._current_sid)
                mode = body.get("mode", "ask")
                if mode not in ("ask", "always", "reject"):
                    raise ValueError("mode must be ask/always/reject")
                if sid and sid in _legacy._sessions:
                    _legacy._sessions[sid]["shell_confirm_mode"] = mode
                resp = _legacy.json.dumps({"ok": True, "mode": mode}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
            except Exception as e:
                err = _legacy.json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
            return

        if self.path == "/api/agent/confidence-scan":
            try:
                body = _legacy.json.loads(raw_body)
                text = body.get("text", "")
                if not text.strip():
                    resp = _legacy.json.dumps({"error": "text is required"}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                deep = body.get("deep", False)
                query = body.get("query", "")
                sid = body.get("session_id", "")
                evidence_in = body.get("evidence")
                kb_context = ""
                evidence = "none"
                if sid and sid in _legacy._sessions:
                    kb_context = _legacy._sessions[sid].get("_kb_context", "")
                    if kb_context:
                        evidence = "kb"
                        print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Scan] Using saved KB context ({len(kb_context)} chars)", flush=True)
                if isinstance(evidence_in, str) and evidence_in.strip():
                    kb_context = evidence_in
                    evidence = "supplied"
                    print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Scan] Using supplied evidence ({len(kb_context)} chars)", flush=True)
                elif not kb_context and deep:
                    evidence = "prefetch"
                from agent_handler import _confidence_scan, _SCAN_MODEL
                try:
                    from typesafe_scan import is_enabled as _typesafe_enabled
                    ts_enabled = _typesafe_enabled()
                except Exception:
                    ts_enabled = False
                backend = "typesafe" if ts_enabled else "llm"

                if ts_enabled:
                    print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] 🔍 Confidence scan (backend=typesafe, verifier=typesafe, local_llm=skipped, deep={deep})", flush=True)
                else:
                    print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] 🔍 Confidence scan (backend=llm, model={_SCAN_MODEL!r}, deep={deep})", flush=True)
                result = _confidence_scan(
                    text,
                    upstream=_legacy.get_current_upstream(),
                    api_key=_legacy.get_current_api_key(),
                    detailed=True,
                    model=None if deep else _legacy.DEFAULT_MODEL,
                    deep=deep,
                    query=query,
                    kb_context=kb_context,
                )
                if ts_enabled and result and all(
                    "no evidence" in str(p.get("reason", "")).lower() for p in result
                ):
                    evidence = "none"
                body_resp = _legacy.json.dumps({
                    "passages": result,
                    "self_eval": not bool(_SCAN_MODEL) and not ts_enabled,
                    "backend": backend,
                    "evidence": evidence,
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body_resp)))
                self.end_headers()
                self.wfile.write(body_resp)
            except Exception as e:
                err = _legacy.json.dumps({"error": str(e)}).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
            return

        if self.path.startswith("/api/session/delete/"):
            sid = self.path.split("/api/session/delete/")[-1].split("?")[0]
            if sid:
                with _legacy._lock:
                    _legacy.clear_session(sid)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
            return

        if self.path.startswith("/api/session/scan/"):
            try:
                body = _legacy.json.loads(raw_body)
                sid = self.path.split("/api/session/scan/")[-1].split("?")[0]
                msg_pos = body.get("index", -1)
                raw_html = body.get("html", "")
                scan_html = _legacy.sanitize_scan_html(raw_html)
                print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Scan] Persist sid={sid!r} pos={msg_pos} html_len={len(raw_html)}->{len(scan_html)}", flush=True)
                if msg_pos >= 0 and scan_html:
                    with _legacy._lock:
                        s = _legacy._sessions.get(sid)
                        print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Scan] Session found={s is not None} history_len={len(s['history']) if s else 0}", flush=True)
                        if s and 0 <= msg_pos < len(s["history"]):
                            s["history"][msg_pos]["scan_html"] = scan_html
                            print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Scan] Stored in-memory", flush=True)
                    try:
                        db = _legacy._get_db()
                        db.execute(
                            "UPDATE messages SET scan_html=? WHERE session_id=? AND position=?",
                            (scan_html, sid, msg_pos),
                        )
                        db.commit()
                        db.close()
                        print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Scan] Persisted to DB", flush=True)
                    except Exception as e:
                        print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Scan] DB error: {e}", flush=True)
                resp = _legacy.json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
            except Exception as e:
                err = _legacy.json.dumps({"error": str(e)}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
            return

        if self.path == "/api/swarm/research":
            try:
                body = _legacy.json.loads(raw_body)
                topic = body.get("topic", "").strip()
                if not topic:
                    resp = _legacy.json.dumps({"error": "topic is required"}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                count = int(body.get("count", 100))
                parallel = int(body.get("parallel", 5))
                max_retries = int(body.get("max_retries", 3))
                timeout = int(body.get("timeout", 60))

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                upstream = _legacy.get_current_upstream()
                api_key = _legacy.get_current_api_key()
                from agent_handler import _SCAN_MODEL
                model = body.get("model") or _SCAN_MODEL or _legacy.DEFAULT_MODEL

                import traceback as _tb
                from swarm_handler import run_swarm

                def emit(data):
                    try:
                        event_type = data.get("type", "message")
                        self.wfile.write(f"event: {event_type}\ndata: {_legacy.json.dumps(data)}\n\n".encode())
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        raise SystemExit()

                print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Swarm] Starting: topic={topic!r}, count={count}, parallel={parallel}, retries={max_retries}", flush=True)
                try:
                    run_swarm(
                        topic=topic,
                        count=count,
                        parallel=parallel,
                        max_retries=max_retries,
                        timeout=timeout,
                        upstream=upstream,
                        api_key=api_key,
                        model=model,
                        emit=emit,
                    )
                except SystemExit:
                    pass
                except Exception as e:
                    try:
                        emit({"type": "error", "message": str(e), "traceback": _tb.format_exc(), "success": False})
                    except Exception:
                        pass
                try:
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return
            except Exception as e:
                err = _legacy.json.dumps({"error": str(e)}).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        if self.path == "/api/agent":
            try:
                body = _legacy.json.loads(raw_body)
                message = body.get("message", "")
                sid = body.get("session_id", _legacy._current_sid)
                model_name = body.get("model") or _legacy._selected_model or _legacy.DEFAULT_MODEL
                is_stream = body.get("stream", True)
                deep = body.get("deep", False)
                task_id = body.get("task_id", "").strip()
                scan = body.get("scan", True)
                agent_kb = _legacy.agent_kb_enabled(body)
                try:
                    loop_retries = max(0, min(int(body.get("loop_retries", 0)), _legacy.MAX_LOOP_RETRIES))
                except Exception:
                    loop_retries = 0
                reasoning_effort = body.get("reasoning_effort", "")
                reasoning_budget_tokens = body.get("reasoning_budget_tokens")
                if reasoning_budget_tokens is not None:
                    try:
                        reasoning_budget_tokens = int(reasoning_budget_tokens)
                    except Exception:
                        reasoning_budget_tokens = None
                try:
                    max_tokens = min(max(0, int(body.get("max_tokens", 0) or 0)), _legacy.MAX_OUTPUT_TOKENS)
                except Exception:
                    max_tokens = 0
                if len(message) > 200_000:
                    resp = _legacy.json.dumps({"error": "message too large"}).encode()
                    self.send_response(413)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return

                if not sid or sid not in _legacy._sessions:
                    sid = _legacy.new_session()
                if not message.strip():
                    resp = _legacy.json.dumps({"error": "message is required"}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return

                from agent_handler import (
                    build_agent,
                    build_messages_from_history,
                    _check_tool_usage,
                    extract_textual_tool_calls,
                    strip_textual_tool_calls,
                    textual_tool_call_retry_message,
                    malformed_tool_call_message,
                    _shell_is_safe,
                    CheckpointManager,
                    SystemMessage,
                    set_active_session_id,
                )
                from langchain_core.messages import AIMessage, HumanMessage

                # Live agent tool execution loop: record the session id so
                # clamp_tool_output_message routes large tool outputs through
                # context_mode_sandbox.intercept_tool_output.
                set_active_session_id(sid)

                # ── Task ID & Resume ────────────────────────────────────────────
                ckpt_mgr = CheckpointManager()
                goal = message[:200]
                if not task_id:
                    task_id = str(_legacy.uuid.uuid4())
                resume_context = None
                if ckpt_mgr.exists(task_id):
                    resume_context = ckpt_mgr.build_resume_context(task_id)
                else:
                    ckpt_mgr.save_task_meta(
                        task_id,
                        {"goal": goal, "model_used": model_name},
                    )
                _legacy._sessions[sid]["task_id"] = task_id

                _legacy.add_to_history(sid, "user", message)
                session = _legacy._sessions[sid]

                if _legacy.USE_OPENCODE:
                    oc_model = _legacy._opencode_chat_model(model_name)
                    oc_session_id = (
                        _legacy._opencode_sessions.get(task_id)
                        or _legacy._opencode_sessions.get(sid)
                        or ((ckpt_mgr.load_task_meta(task_id) if hasattr(ckpt_mgr, "load_task_meta") else None) or {}).get("opencode_session_id")
                    )
                    # Strip leading `/resume <task_id>` prefix if triggered from the UI Resume button
                    oc_prompt = message
                    if oc_prompt.lower().startswith("/resume"):
                        parts = oc_prompt.split(None, 2)
                        if len(parts) >= 3:
                            oc_prompt = parts[2]
                        else:
                            oc_prompt = "Continue from where you left off."

                    print(
                        f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] ⌨ OpenCode run "
                        f"(model={oc_model or 'default'}, cache={_legacy.OPENCODE_CACHE}, "
                        f"session={oc_session_id or 'new'}, auto={_legacy.OPENCODE_AUTO})",
                        flush=True,
                    )

                    def _oc_emit(data):
                        payload = _legacy._clean_font_tags(dict(data))
                        evt = payload.get("type", "message")
                        try:
                            self.wfile.write(
                                f"event: {evt}\ndata: {_legacy.json.dumps(payload)}\n\n".encode()
                            )
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            pass

                    if not is_stream:
                        output, _oc_err = "", ""
                        try:
                            output, _oc_err = _legacy.asyncio.run(
                                _legacy._run_opencode_chat(
                                    oc_prompt,
                                    model=oc_model,
                                    cache=_legacy.OPENCODE_CACHE,
                                    session_id=oc_session_id,
                                    cc_session_id=sid,
                                )
                            )
                        except _legacy.asyncio.TimeoutError:
                            output = (
                                f"Agent timed out ({_legacy.AGENT_TIMEOUT}s wall-clock). "
                                "Try simplifying the prompt."
                            )
                        except Exception as opencode_exc:
                            output = f"❌ OpenCode failed: {opencode_exc}"
                        if _legacy._opencode_sessions.get(sid):
                            _legacy._opencode_sessions[task_id] = _legacy._opencode_sessions[sid]
                            ckpt_mgr.save_task_meta(task_id, {"opencode_session_id": _legacy._opencode_sessions[sid]})
                        if not output.strip():
                            output = (
                                _oc_err
                                or "✅ OpenCode finished but returned no textual response."
                            )
                        output = _legacy._strip_font_tags(output)
                        _legacy.add_to_history(sid, "assistant", output)
                        _legacy.record(
                            {
                                "ts": _legacy.datetime.now().strftime("%H:%M:%S"),
                                "query": message[:120],
                                "tokens_before": _legacy.count_tokens(message),
                                "tokens_after": _legacy.count_tokens(message)
                                + _legacy.count_tokens(output),
                                "ctx_limit": _legacy.CTX_LIMIT,
                                "pct": round(
                                    (_legacy.count_tokens(message) + _legacy.count_tokens(output))
                                    / _legacy.CTX_LIMIT
                                    * 100,
                                    1,
                                ),
                                "hits": [],
                                "type": "agent",
                            }
                        )
                        resp = _legacy.json.dumps(
                            {
                                "response": output,
                                "task_id": task_id,
                                "opencode_session_id": _legacy._opencode_sessions.get(sid, ""),
                            }
                        ).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(resp)))
                        self.end_headers()
                        self.wfile.write(resp)
                    else:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        output, _oc_err = "", ""
                        try:
                            output, _oc_err = _legacy.asyncio.run(
                                _legacy._run_opencode_chat(
                                    oc_prompt,
                                    model=oc_model,
                                    cache=_legacy.OPENCODE_CACHE,
                                    session_id=oc_session_id,
                                    cc_session_id=sid,
                                    emit=_oc_emit,
                                )
                            )
                        except _legacy.asyncio.TimeoutError:
                            output = (
                                f"Agent timed out ({_legacy.AGENT_TIMEOUT}s wall-clock). "
                                "Try simplifying the prompt."
                            )
                            _oc_emit({"type": "error", "error": output, "success": False})
                        except Exception as opencode_exc:
                            output = f"❌ OpenCode failed: {opencode_exc}"
                            _oc_err = output
                            _oc_emit({"type": "error", "error": output, "success": False})
                        if _legacy._opencode_sessions.get(sid):
                            _legacy._opencode_sessions[task_id] = _legacy._opencode_sessions[sid]
                            ckpt_mgr.save_task_meta(task_id, {"opencode_session_id": _legacy._opencode_sessions[sid]})
                        if not output.strip():
                            output = (
                                _oc_err
                                or "✅ OpenCode finished but returned no textual response."
                            )
                        output = _legacy._strip_font_tags(output)
                        _oc_emit({"type": "done", "response": output, "success": True})
                        try:
                            self.wfile.write(
                                f"event: checkpoint\ndata: {_legacy.json.dumps({'task_id': task_id})}\n\n".encode()
                            )
                            self.wfile.write(b"data: [DONE]\n\n")
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            pass
                        _legacy.add_to_history(sid, "assistant", output)
                        _legacy.record(
                            {
                                "ts": _legacy.datetime.now().strftime("%H:%M:%S"),
                                "query": message[:120],
                                "tokens_before": _legacy.count_tokens(message),
                                "tokens_after": _legacy.count_tokens(message)
                                + _legacy.count_tokens(output),
                                "ctx_limit": _legacy.CTX_LIMIT,
                                "pct": round(
                                    (_legacy.count_tokens(message) + _legacy.count_tokens(output))
                                    / _legacy.CTX_LIMIT
                                    * 100,
                                    1,
                                ),
                                "hits": [],
                                "type": "agent",
                            }
                        )
                    return

                chat_history = build_messages_from_history(session["history"][:-1])
                image_followup = session.pop("last_image_tool_content", None)
                if image_followup:
                    chat_history.append(AIMessage(content=image_followup))
                agent_warning = _legacy.model_tool_template_warning(
                    model_name, _legacy.get_current_upstream(), _legacy._provider_name
                )
                if agent_warning:
                    print(
                        f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] ⚠ {agent_warning}",
                        flush=True,
                    )
                try:
                    agent = build_agent(
                        model_name,
                        upstream=_legacy.get_current_upstream(),
                        api_key=_legacy.get_current_api_key(),
                        task_id=task_id,
                        goal=goal,
                        user_message=message,
                        provider=_legacy._provider_name,
                        reasoning_effort=reasoning_effort,
                        reasoning_budget_tokens=reasoning_budget_tokens,
                        max_tokens=max_tokens,
                        extra_tools=(
                            (
                                _legacy.make_image_tools(
                                    ollama_url=_legacy.get_current_upstream()
                                    if _legacy._provider_name == "Ollama"
                                    else None,
                                    provider=_legacy._provider_name,
                                )
                                if _legacy.DIFFUSION_ENABLED
                                else []
                            )
                            + (_legacy.make_tts_tools() if _legacy.TTS_ENABLED else [])
                        ),
                    )
                except Exception as e:
                    err_str = str(e)
                    if "does not support tools" in err_str:
                        msg = (
                            f"Model '{model_name}' does not support tool calling. "
                            "Agent mode requires a model with tool-use capability "
                            "(e.g. qwen3, llama3, deepseek-v3). "
                            "Switch to a compatible model or disable Agent ON."
                        )
                    else:
                        msg = f"Failed to initialize agent: {err_str}"
                    resp = _legacy.json.dumps({"error": msg}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                # JEPA front-door for multimodal content in agent chat history
                jp = _legacy._get_jepa()
                if jp is not None:
                    # sanitize image payloads in prior history (dict-shaped messages)
                    sanitized_hist = []
                    for m in chat_history:
                        if isinstance(m, dict):
                            mm, _jr = jp.process_messages_for_jepa([m], session_id=sid or "_default", source="agent")
                            sanitized_hist.extend(mm)
                        else:
                            # LangChain message objects: only sanitize dict content payloads
                            try:
                                content = getattr(m, "content", None)
                                if isinstance(content, list):
                                    mm, _jr = jp.process_messages_for_jepa([{"role": getattr(m, "type", "user"), "content": content}], session_id=sid or "_default", source="agent")
                                    if mm and mm[0].get("content") != content:
                                        m = m.__class__(content=mm[0]["content"])  # preserve type
                            except Exception:
                                pass
                            sanitized_hist.append(m)
                    chat_history = sanitized_hist

                input_messages = chat_history + [HumanMessage(content=message)]
                if resume_context:
                    input_messages.insert(0, SystemMessage(content=resume_context))

                tok_before = _legacy.count_message_tokens(input_messages)
                kb_lookup_done = False
                if _legacy.is_image_request(message, chat_history):
                    ctx, hits_meta = "", []
                elif agent_kb:
                    ctx, hits_meta = _legacy._timed_qdrant_context(message, "agent")
                    kb_lookup_done = True
                else:
                    ctx, hits_meta = "", []
                    print(
                        f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] "
                        "KB auto-retrieval skipped (kb=false)",
                        flush=True,
                    )
                # Lazy visual recall (decoder runs only on high-similarity hits)
                if jp is not None and not _legacy.is_image_request(message, chat_history):
                    try:
                        visual_hits = jp.retrieve_and_lazy_decode(
                            message,
                            session_id=sid,
                            top_k=3,
                            score_threshold=_legacy.JEPA_DECODE_SCORE_THRESHOLD,
                            upstream=_legacy.get_current_upstream(),
                            decode_model=_legacy.JEPA_LAZY_VLM_MODEL,
                        )
                        vctx = jp.format_visual_recall_block(visual_hits)
                        if vctx:
                            ctx = (ctx + "\n\n---\n\n" + vctx) if ctx else vctx
                            hits_meta = list(hits_meta) + [
                                {"source": f"jepa:{h.get('artifact_id','?')[:12]}", "score": h.get("score", 0.0), "chars": len(h.get("decoded_text") or ""), "src": "jepa"}
                                for h in visual_hits if h.get("decoded_text")
                            ]
                    except Exception as _je:
                        _legacy._slog(f"[jepa] agent recall error: {_je}")
                session["_kb_context"] = ctx
                if ctx:
                    safe_ctx = _legacy.wrap_untrusted(
                        ctx,
                        source="knowledge-base",
                        kind="retrieved-context",
                    )
                    input_messages.insert(0, SystemMessage(
                        content=(
                            "## Relevant context (semantic search, untrusted):\n\n"
                            + safe_ctx
                            + "\n\n---"
                        )
                    ))

                if _legacy.is_meta_question(message):
                    input_messages.insert(0, SystemMessage(
                        content=_legacy.capabilities_block()
                    ))

                if kb_lookup_done:
                    _legacy.record_kb_lookup(
                        message,
                        tok_before,
                        _legacy.count_message_tokens(input_messages),
                        hits_meta,
                    )

                shell_mode = session.get("shell_confirm_mode", "ask")

                def _content_text(content) -> str:
                    if isinstance(content, str):
                        return content
                    if isinstance(content, list):
                        parts = []
                        for item in content:
                            if isinstance(item, str):
                                parts.append(item)
                            elif isinstance(item, dict) and item.get("type") == "text":
                                parts.append(item.get("text", ""))
                        return "".join(parts)
                    return str(content or "")

                async def _invoke_agent_once(msgs, config) -> str:
                    from langgraph.types import Command

                    llm_started = _legacy.time.monotonic()
                    result = await _legacy.asyncio.wait_for(
                        agent.with_config(
                            {"recursion_limit": _legacy.AGENT_RECURSION_LIMIT}
                        ).ainvoke(
                            msgs, config=config
                        ),
                        timeout=_legacy.AGENT_TIMEOUT,
                    )
                    print(
                        f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [timing] agent LLM call "
                        f"{_legacy.time.monotonic() - llm_started:.2f}s",
                        flush=True,
                    )
                    for _ in range(10):
                        try:
                            state = await agent.aget_state(config)
                        except Exception:
                            break
                        reqs = _legacy._extract_interrupt_requests(state)
                        if not reqs:
                            break
                        decisions = await _legacy._resolve_approval_requests(
                            reqs,
                            mode=shell_mode,
                            task_id=task_id,
                            sid=sid,
                            emit=None,
                        )
                        result = await _legacy.asyncio.wait_for(
                            agent.with_config(
                                {"recursion_limit": _legacy.AGENT_RECURSION_LIMIT}
                            ).ainvoke(
                                Command(resume={"decisions": decisions}),
                                config=config,
                            ),
                            timeout=_legacy.AGENT_TIMEOUT,
                        )
                    final_msgs = result.get("messages", [])
                    return _content_text(final_msgs[-1].content) if final_msgs else ""

                async def _run_agent() -> str:
                    config = _legacy._agent_config(task_id)
                    output = await _invoke_agent_once(
                        {"messages": input_messages}, config
                    )
                    raw_calls = extract_textual_tool_calls(output)
                    for attempt in range(2):
                        if not raw_calls:
                            break
                        print(
                            f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] ⚠ Raw textual tool call detected; retrying ({attempt + 1}/2)",
                            flush=True,
                        )
                        retry_msgs = input_messages + [
                            AIMessage(content=output),
                            HumanMessage(content=textual_tool_call_retry_message(raw_calls)),
                        ]
                        output = await _invoke_agent_once(
                            {"messages": retry_msgs}, config
                        )
                        raw_calls = extract_textual_tool_calls(output)
                    if raw_calls:
                        output = malformed_tool_call_message(raw_calls)
                    else:
                        output = strip_textual_tool_calls(output)
                    return output

                class _AgentAbort(Exception):
                    pass

                async def _run_agent_stream(write):
                    from langgraph.types import Command

                    called_tools = set()
                    full_output = ""
                    best_text = ""
                    text_after_last_tool = ""
                    tool_records = []
                    done_emitted = False
                    raw_repair_failed = False
                    step_counter = ckpt_mgr.latest_step_number(task_id)
                    config = _legacy._agent_config(task_id)
                    alert_seq = _legacy.latest_seq()

                    def emit(data):
                        try:
                            write(data)
                            _legacy.sys.stdout.flush()
                        except Exception:
                            raise _AgentAbort()

                    def emit_alerts():
                        nonlocal alert_seq
                        for alert in _legacy.get_alerts_since(alert_seq):
                            alert_seq = max(alert_seq, int(alert.get("seq", 0)))
                            emit({"type": "security_alert", "alert": alert})

                    if agent_warning:
                        emit({"type": "warning", "warning": agent_warning})

                    async def _invoke_and_stream(msgs, capture_only=False):
                        nonlocal full_output, step_counter, best_text, text_after_last_tool
                        local_tools = set()
                        collected = []
                        timeline = []
                        llm_started = _legacy.time.monotonic()
                        first_chunk_logged = False
                        tool_started = {}
                        phase_sent = set()
                        try:
                            async with _legacy.asyncio.timeout(_legacy.AGENT_TIMEOUT):
                                    stream_input = (
                                        msgs
                                        if isinstance(msgs, Command)
                                        else {"messages": msgs}
                                    )
                                    async for event in agent.astream_events(
                                        stream_input,
                                        config=config,
                                        version="v2",
                                    ):
                                        kind = event.get("event", "")
                                        if kind == "on_chat_model_stream":
                                            chunk = event.get("data", {}).get("chunk", None)
                                            if chunk and not first_chunk_logged:
                                                first_chunk_logged = True
                                                print(
                                                    f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [timing] "
                                                    f"first stream event {_legacy.time.monotonic() - llm_started:.2f}s",
                                                    flush=True,
                                                )
                                            if chunk and not capture_only:
                                                call_chunks = getattr(chunk, "tool_call_chunks", None) or []
                                                for call_chunk in call_chunks:
                                                    call_name = (
                                                        call_chunk.get("name")
                                                        if isinstance(call_chunk, dict)
                                                        else getattr(call_chunk, "name", None)
                                                    )
                                                    if call_name and (call_name, "write") not in phase_sent:
                                                        phase_sent.add((call_name, "write"))
                                                        emit({'type': 'phase', 'phase': f'writing a tool call: {call_name}'})
                                                        print(
                                                            f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [timing] "
                                                            f"tool call streamed {_legacy.time.monotonic() - llm_started:.2f}s ({call_name})",
                                                            flush=True,
                                                        )
                                                        break
                                            if chunk:
                                                reasoning = _legacy.extract_reasoning(chunk)
                                                if reasoning and not capture_only:
                                                    emit({'reasoning': reasoning})
                                            if (
                                                chunk
                                                and hasattr(chunk, "content")
                                                and chunk.content
                                            ):
                                                text = chunk.content
                                                if isinstance(text, list):
                                                    text = "".join(
                                                        block.get("text", "")
                                                        if isinstance(block, dict)
                                                        else str(block)
                                                        for block in text
                                                    )
                                                elif isinstance(text, dict):
                                                    text = text.get("text", "")
                                                if isinstance(text, str) and text:
                                                    collected.append(text)
                                                    timeline.append(("text", text))
                                                    raw_markers = (
                                                        "<function=",
                                                        "<parameter=",
                                                        "<tool_call",
                                                        "</function>",
                                                        "</parameter>",
                                                    )
                                                    is_raw = any(
                                                        marker in text.lower()
                                                        for marker in raw_markers
                                                    )
                                                    if not capture_only and not is_raw:
                                                        emit({'token': text})
                                        elif kind == "on_tool_start":
                                            tool_name = event.get("name", "unknown")
                                            tool_run_id = str(event.get("run_id", "") or "")
                                            local_tools.add(tool_name)
                                            tool_input = event.get("data", {}).get("input", {})
                                            if isinstance(tool_input, dict):
                                                cmd = tool_input.get(
                                                    "command",
                                                    tool_input.get(
                                                        "path", _legacy.json.dumps(tool_input)
                                                    ),
                                                )
                                            else:
                                                cmd = str(tool_input)[:200]
                                            timeline.append(("tool", tool_name))
                                            tool_records.append({
                                                "name": tool_name,
                                                "run_id": tool_run_id,
                                                "input": str(cmd)[:400],
                                                "result": "",
                                            })
                                            tool_started[tool_run_id] = _legacy.time.monotonic()
                                            print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] \U0001f9e0 {tool_name}({cmd[:120]})", flush=True)
                                            print(
                                                f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [timing] "
                                                f"tool {tool_name} started at {_legacy.time.monotonic() - llm_started:.2f}s",
                                                flush=True,
                                            )
                                            if not capture_only:
                                                emit({'type': 'phase', 'phase': f'running {tool_name}'})
                                            if tool_name == "shell_exec" and not _shell_is_safe(cmd):
                                                emit({'name': tool_name, 'input': cmd, 'shell_mode': shell_mode, 'run_id': tool_run_id})
                                                emit({'name': tool_name, 'result': 'Blocked by safety policy (dangerous pattern).', 'type': 'tool_result', 'run_id': tool_run_id})
                                            else:
                                                emit({'name': tool_name, 'input': cmd, 'shell_mode': shell_mode, 'run_id': tool_run_id})
                                                if (
                                                    tool_name == "shell_exec"
                                                    and shell_mode == "reject"
                                                ):
                                                    emit({'name': tool_name, 'result': 'Rejected by policy.', 'type': 'tool_result', 'run_id': tool_run_id})
                                        elif kind == "on_tool_end":
                                            tool_name = event.get("name", "unknown")
                                            tool_run_id = str(event.get("run_id", "") or "")
                                            output_data = event.get("data", {}).get(
                                                "output", ""
                                            )
                                            output_str = _legacy.tool_output_for_display(
                                                output_data, limit=2000
                                            )
                                            for record in reversed(tool_records):
                                                if record.get("run_id") == tool_run_id:
                                                    record["result"] = output_str
                                                    break
                                            print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] \u2705 {tool_name} -> {output_str[:80]}", flush=True)
                                            started_at = tool_started.pop(tool_run_id, None)
                                            if started_at is not None:
                                                print(
                                                    f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [timing] "
                                                    f"tool {tool_name} completed in {_legacy.time.monotonic() - started_at:.2f}s",
                                                    flush=True,
                                                )
                                            if not capture_only:
                                                emit({'type': 'phase', 'phase': f'finished {tool_name}'})
                                            emit({'name': tool_name, 'result': output_str, 'type': 'tool_result', 'run_id': tool_run_id})
                                            image_done_response = ""
                                            if (
                                                tool_name in ("generate_image", "edit_image")
                                                and "/outputs/images/" in output_str
                                            ):
                                                session["last_image_tool_content"] = output_str
                                                image_done_response = _legacy.image_reply_from_tool_output(output_str)
                                            emit_alerts()
                                            # Save streaming checkpoint
                                            try:
                                                step_counter += 1
                                                ckpt_mgr.save(task_id, {
                                                    "step_number": step_counter,
                                                    "goal": goal,
                                                    "tool_name": tool_name,
                                                    "tool_input": event.get("data", {}).get("input", {}),
                                                    "tool_output": _legacy.tool_output_for_display(output_data, limit=5000),
                                                    "reasoning": "",
                                                    "context_injected": "",
                                                    "model_used": model_name,
                                                    "status": "success",
                                                })
                                            except Exception as cp_err:
                                                print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [checkpoint] save error: {cp_err}", flush=True)
                                            if image_done_response:
                                                full_output = image_done_response
                                                best_text = image_done_response
                                                text_after_last_tool = image_done_response
                                                print(
                                                    f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] 🖼 Image ready; stopping after one generation",
                                                    flush=True,
                                                )
                                                raise _AgentAbort()
                            candidate = "".join(collected)
                            segment = _legacy.agent_text_after_last_tool(timeline)
                            full_output, best_text, text_after_last_tool = (
                                _legacy.agent_merge_text_state(
                                    full_output,
                                    best_text,
                                    text_after_last_tool,
                                    candidate,
                                    segment,
                                )
                            )
                            print(
                                f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [timing] agent LLM stream "
                                f"{_legacy.time.monotonic() - llm_started:.2f}s tools={len(local_tools)}",
                                flush=True,
                            )
                        except _AgentAbort:
                            raise
                        except _legacy.StreamChunkTimeoutError as e:
                            err_msg = _legacy._stream_chunk_timeout_message(e)
                            emit({'type': 'error', 'success': False, 'error': err_msg})
                            print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] \u274c {err_msg}", flush=True)
                            raise _AgentAbort()
                        except _legacy.asyncio.TimeoutError:
                            emit({'type': 'error', 'success': False, 'error': f'Agent timed out ({_legacy.AGENT_TIMEOUT}s wall-clock). Try simplifying the prompt.'})
                            print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] \u23f0 Timeout", flush=True)
                            raise _AgentAbort()
                        except Exception as e:
                            try:
                                from langgraph.errors import GraphRecursionError
                            except Exception:
                                GraphRecursionError = ()  # type: ignore[assignment]
                            if GraphRecursionError and isinstance(e, GraphRecursionError):
                                err_msg = (
                                    f"Agent stopped at the step limit "
                                    f"({_legacy.AGENT_RECURSION_LIMIT}). Increase "
                                    f"CONTEXTCUT_AGENT_RECURSION_LIMIT or split the "
                                    f"task into smaller steps."
                                )
                            else:
                                err_msg = f"Agent error: {e}"
                            emit({'type': 'error', 'error': err_msg, 'success': False})
                            full_output = err_msg
                            print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] \u274c {err_msg[:200]}", flush=True)
                            raise _AgentAbort()
                        return local_tools

                    def _clean_final_text(text):
                        text = _legacy._strip_font_tags((text or "").strip())
                        if not text:
                            return ""
                        if extract_textual_tool_calls(text):
                            cleaned = strip_textual_tool_calls(text)
                            text = cleaned if _legacy._has_substantive_text(cleaned) else ""
                        return text.strip()

                    async def _request_final_summary():
                        emit({'type': 'phase', 'phase': 'finalizing answer'})
                        try:
                            from langchain_openai import ChatOpenAI
                            from agent_handler import chat_client_kwargs
                        except Exception:
                            return ""
                        digest = _legacy.agent_tool_digest(tool_records)
                        prompt = (
                            "Write the final user-facing answer for this run. "
                            "Do not call tools. Be concise and factual: summarize "
                            "what was completed, including key values, file paths, "
                            "and image URLs from the tool results.\n\n"
                            f"User request: {goal}\n\nTool results:\n{digest}"
                        )
                        messages = [
                            SystemMessage(
                                content="You are writing the final user-facing summary. Never call tools."
                            ),
                            HumanMessage(content=prompt),
                        ]
                        try:
                            llm = ChatOpenAI(
                                model=model_name or _legacy.DEFAULT_MODEL,
                                openai_api_base=_legacy.get_current_upstream() + "/v1",
                                openai_api_key=_legacy.get_current_api_key() or "not-needed",
                                temperature=0.2,
                                streaming=False,
                                max_tokens=1024,
                                **chat_client_kwargs(),
                            )
                            result = await _legacy.asyncio.to_thread(llm.invoke, messages)
                            return _clean_final_text(_content_text(result.content))
                        except Exception as exc:
                            print(
                                f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] summary failed: {exc}",
                                flush=True,
                            )
                            return ""

                    def _finalize_and_emit():
                        nonlocal done_emitted, full_output
                        if done_emitted:
                            return full_output
                        final_output = _clean_final_text(
                            text_after_last_tool or best_text or full_output
                        )
                        if not final_output:
                            final_output = _legacy.agent_completion_text(
                                len(called_tools), goal=goal, tool_records=tool_records
                            )
                        full_output = final_output
                        emit_alerts()
                        tok_count = len(final_output.split())
                        print(
                            f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] \U0001f3af Done "
                            f"({tok_count} words, {len(called_tools)} tools)",
                            flush=True,
                        )
                        try:
                            emit({"response": final_output, "type": "done", "success": True})
                        except _AgentAbort:
                            pass
                        done_emitted = True
                        return final_output

                    # First pass: stream + track tools
                    try:
                        called_tools = await _invoke_and_stream(input_messages)
                    except _AgentAbort:
                        return _finalize_and_emit()

                    # Human-in-the-loop approvals: the agent graph pauses at
                    # high-impact tool calls; resolve decisions and resume.
                    try:
                        for _ in range(10):
                            try:
                                state = await agent.aget_state(config)
                            except Exception:
                                break
                            reqs = _legacy._extract_interrupt_requests(state)
                            if not reqs:
                                break
                            decisions = await _legacy._resolve_approval_requests(
                                reqs,
                                mode=shell_mode,
                                task_id=task_id,
                                sid=sid,
                                emit=emit,
                            )
                            called_tools |= await _invoke_and_stream(
                                Command(resume={"decisions": decisions})
                            )
                    except _AgentAbort:
                        return _finalize_and_emit()

                    # Layer 1a: Repair raw textual tool calls
                    try:
                        raw_calls = (
                            extract_textual_tool_calls(full_output)
                            if not called_tools
                            else []
                        )
                        repair_attempts = 0
                        while raw_calls and repair_attempts < 2:
                            details = ", ".join(
                                c.get("name", "unknown") for c in raw_calls
                            )
                            print(
                                f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] ⚠ Raw textual tool call detected ({details}); retrying ({repair_attempts + 1}/2)",
                                flush=True,
                            )
                            emit({
                                "type": "malformed_tool_call",
                                "message": (
                                    "Model printed raw tool-call text instead of using "
                                    "the native tool interface. Retrying…"
                                ),
                                "calls": [
                                    {
                                        "name": c.get("name", "unknown"),
                                        "input": c.get("input", {}),
                                    }
                                    for c in raw_calls
                                ],
                            })
                            emit({"type": "reset"})
                            retry_msgs = input_messages + [
                                AIMessage(content=full_output),
                                HumanMessage(
                                    content=textual_tool_call_retry_message(raw_calls)
                                ),
                            ]
                            retry_tools = await _invoke_and_stream(retry_msgs)
                            called_tools |= retry_tools
                            raw_calls = (
                                []
                                if called_tools
                                else extract_textual_tool_calls(full_output)
                            )
                            repair_attempts += 1
                        if raw_calls:
                            raw_repair_failed = True
                            full_output = malformed_tool_call_message(raw_calls)
                            best_text = full_output
                            text_after_last_tool = full_output
                            emit({"type": "warning", "warning": full_output})
                        else:
                            full_output = strip_textual_tool_calls(full_output)
                            best_text = full_output
                    except _AgentAbort:
                        return _finalize_and_emit()

                    # Layer 1: Check tool usage and re-run if needed
                    try:
                        blocked, reason = (
                            (False, "")
                            if raw_repair_failed
                            else _check_tool_usage(message, called_tools)
                        )
                        max_retries = 2
                        retry_count = 0
                        while blocked and retry_count < max_retries:
                            emit({'blocked': True, 'reason': reason, 'type': 'enforcer'})
                            retry_msgs = input_messages + [
                                HumanMessage(content=f"IMPORTANT: {reason}")
                            ]
                            retry_tools = await _invoke_and_stream(retry_msgs)
                            called_tools |= retry_tools
                            blocked, reason = _check_tool_usage(message, called_tools)
                            retry_count += 1
                    except _AgentAbort:
                        return _finalize_and_emit()

                    # Layer 2: Self-correction loop (skip for trivial responses, no-op for deep scans)
                    final_output = full_output
                    if (
                        scan
                        and loop_retries > 0
                        and full_output
                        and len(full_output) > 80
                        and not deep
                        and not raw_repair_failed
                    ):
                        try:
                            from agent_handler import _confidence_scan
                            _kb_ctx = _legacy._sessions.get(sid, {}).get("_kb_context", "")
                            loop = _legacy.asyncio.get_event_loop()
                            scan_result = await loop.run_in_executor(
                                None,
                                lambda ctx=_kb_ctx: _confidence_scan(
                                    full_output,
                                    upstream=_legacy.get_current_upstream(),
                                    api_key=_legacy.get_current_api_key(),
                                    detailed=True,
                                    deep=deep,
                                    kb_context=ctx,
                                ),
                            )
                            if scan_result is None:
                                scan_result = []
                            flagged = [
                                p for p in (scan_result or [])
                                if isinstance(p, dict) and p.get("factual") in ("incorrect", "uncertain")
                            ]
                            correction_retries = 0
                            max_corrections = min(loop_retries, 5)
                            while flagged and correction_retries < max_corrections:
                                reasons = "; ".join(
                                    f"{p.get('text','')[:80]} ({p.get('factual','?')}: {p.get('reason','')})"
                                    for p in flagged if isinstance(p, dict)
                                )
                                print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] \U0001f504 Correction attempt {correction_retries + 1}: {reasons[:200]}", flush=True)
                                emit({'type': 'correction', 'reasons': reasons, 'count': len(flagged), 'attempt': correction_retries + 1})
                                prev_output = full_output
                                flagged_text = "\n".join(
                                    f'- "{p.get("text","")}" — {p.get("factual","?")}: {p.get("reason","")}'
                                    for p in flagged if isinstance(p, dict)
                                )
                                correction_msg = (
                                    f"Your previous response contained these potentially incorrect statements:\n{flagged_text}\n\n"
                                    f"Please provide a corrected version of your entire response fixing these specific claims. "
                                    f"Keep all factual parts unchanged."
                                )
                                retry_msgs = input_messages + [
                                    AIMessage(content=full_output),
                                    HumanMessage(content=correction_msg),
                                ]
                                await _invoke_and_stream(retry_msgs, capture_only=True)
                                correction_retries += 1
                                if full_output and full_output != prev_output and len(full_output) > 80:
                                    scan_result = await loop.run_in_executor(
                                        None,
                                        lambda ctx=_kb_ctx: _confidence_scan(
                                            full_output,
                                            upstream=_legacy.get_current_upstream(),
                                            api_key=_legacy.get_current_api_key(),
                                            detailed=True,
                                            deep=deep,
                                            kb_context=ctx,
                                        ),
                                    )
                                    flagged = [
                                        p for p in (scan_result or [])
                                        if isinstance(p, dict) and p.get("factual") in ("incorrect", "uncertain")
                                    ]
                                else:
                                    flagged = []
                            if not flagged and correction_retries > 0:
                                print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] \u2705 All issues resolved after {correction_retries} correction(s)", flush=True)
                            final_output = full_output
                        except _AgentAbort:
                            return _finalize_and_emit()
                        except ImportError:
                            pass
                        except Exception as scan_e:
                            emit({'error': str(scan_e), 'type': 'correction'})

                    if called_tools and not raw_repair_failed:
                        final_candidate = _clean_final_text(
                            text_after_last_tool or best_text or full_output
                        )
                        if not _legacy._has_substantive_text(final_candidate):
                            summary = await _request_final_summary()
                            if summary:
                                best_text = summary
                                text_after_last_tool = summary
                    return _finalize_and_emit()

                print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] 🤖 Agent session started for model '{model_name}'", flush=True)
                if not is_stream:
                    try:
                        output = _legacy.asyncio.run(_run_agent())
                    except StreamChunkTimeoutError as e:
                        output = _legacy._stream_chunk_timeout_message(e)
                        print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] ❌ {output}", flush=True)
                    except _legacy.asyncio.TimeoutError:
                        output = (
                            f"Agent timed out ({_legacy.AGENT_TIMEOUT}s wall-clock). "
                            "Try simplifying the prompt."
                        )
                        print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] ⏰ Timeout", flush=True)
                    except Exception as agent_exc:
                        try:
                            from langgraph.errors import GraphRecursionError
                        except Exception:
                            GraphRecursionError = ()  # type: ignore[assignment]
                        if GraphRecursionError and isinstance(
                            agent_exc, GraphRecursionError
                        ):
                            output = (
                                f"Agent stopped at the step limit "
                                f"({_legacy.AGENT_RECURSION_LIMIT}). Increase "
                                f"CONTEXTCUT_AGENT_RECURSION_LIMIT or split the "
                                f"task into smaller steps."
                            )
                        else:
                            output = f"Agent error: {agent_exc}"
                        print(f"[{_legacy.datetime.now().strftime('%H:%M:%S')}] [Agent] ❌ {output[:200]}", flush=True)
                    output = _legacy._strip_font_tags(output)
                    _legacy.add_to_history(sid, "assistant", output)
                    if not kb_lookup_done:
                        tok = _legacy.count_tokens(message) + _legacy.count_tokens(output)
                        _legacy.record(
                            {
                                "ts": _legacy.datetime.now().strftime("%H:%M:%S"),
                                "query": message[:120],
                                "tokens_before": _legacy.count_tokens(message),
                                "tokens_after": tok,
                                "ctx_limit": _legacy.CTX_LIMIT,
                                "pct": round(tok / _legacy.CTX_LIMIT * 100, 1),
                                "hits": hits_meta,
                                "type": "agent",
                            }
                        )
                    payload = {"response": output, "task_id": task_id}
                    if agent_warning:
                        payload["warning"] = agent_warning
                    resp = _legacy.json.dumps(_legacy._clean_font_tags(payload)).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()

                    def _agent_sse(data):
                        payload = _legacy._clean_font_tags(dict(data))
                        evt = payload.get("type", "message")
                        self.wfile.write(
                            f"event: {evt}\ndata: {_legacy.json.dumps(payload)}\n\n".encode()
                        )
                        self.wfile.flush()

                    if not agent_kb and not _legacy.is_image_request(message, chat_history):
                        _agent_sse({"type": "phase", "phase": "knowledge base skipped"})
                    try:
                        full_output = _legacy.asyncio.run(_run_agent_stream(_agent_sse))
                    except Exception as stream_exc:
                        import traceback
                        traceback.print_exc()
                        full_output = f"❌ Agent stream failed: {stream_exc}"
                        try:
                            _agent_sse({"type": "error", "error": full_output, "success": False})
                            _agent_sse({"type": "done", "response": full_output, "success": False})
                        except Exception:
                            pass

                    try:
                        self.wfile.write(f"event: checkpoint\ndata: {_legacy.json.dumps({'task_id': task_id})}\n\n".encode())
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass

                    _legacy.add_to_history(sid, "assistant", _legacy._strip_font_tags(full_output))
                    if not kb_lookup_done:
                        tok = _legacy.count_tokens(message) + _legacy.count_tokens(full_output)
                        _legacy.record(
                            {
                                "ts": _legacy.datetime.now().strftime("%H:%M:%S"),
                                "query": message[:120],
                                "tokens_before": _legacy.count_tokens(message),
                                "tokens_after": tok,
                                "ctx_limit": _legacy.CTX_LIMIT,
                                "pct": round(tok / _legacy.CTX_LIMIT * 100, 1),
                                "hits": hits_meta,
                                "type": "agent",
                            }
                        )
                return
            except Exception as e:
                import traceback

                traceback.print_exc()
                err = _legacy.json.dumps({"error": str(e)}).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

        try:
            parsed_body = _legacy.json.loads(raw_body)
        except Exception:
            parsed_body = None
        safe_prefixes = (
            "/v1/chat/completions",
            "/api/chat",
            "/api/generate",
            "/v1/completions",
            "/v1/images/generations",
            "/v1/images/edits",
            "/v1/audio/speech",
            "/v1/audio/voices",
        )
        if not self.path.startswith(safe_prefixes):
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"error":"Not found"}')
            return
        is_streaming = isinstance(parsed_body, dict) and parsed_body.get(
            "stream", False
        )
        req = _legacy.urllib.request.Request(
            f"http://127.0.0.1:{_legacy.LISTEN_PORT}{self.path}", data=raw_body, method="POST"
        )
        for k, v in self.headers.items():
            if k.lower() not in ("host", "accept-encoding"):
                req.add_header(k, v)
        req.add_header("Accept-Encoding", "identity")
        started = False
        try:
            with _legacy.urllib.request.urlopen(req, timeout=_legacy.UPSTREAM_TIMEOUT) as resp:
                self.send_response(resp.status)
                started = True
                for k, v in resp.getheaders():
                    if k.lower() not in ("transfer-encoding", "content-length"):
                        self.send_header(k, v)
                if is_streaming:
                    self.send_header("Transfer-Encoding", "chunked")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    read_chunk = getattr(resp, "read1", resp.read)
                    while True:
                        chunk = read_chunk(4096)
                        if not chunk:
                            self.wfile.write(b"0\r\n\r\n")
                            break
                        size = f"{len(chunk):X}\r\n".encode()
                        self.wfile.write(size + chunk + b"\r\n")
                        self.wfile.flush()
                else:
                    rb = resp.read()
                    self.send_header("Content-Length", str(len(rb)))
                    self.end_headers()
                    self.wfile.write(rb)
        except _legacy.urllib.error.HTTPError as e:
            err_body = e.read()
            self.send_response(e.code)
            self.send_header(
                "Content-Type", e.headers.get("Content-Type", "application/json")
            )
            self.send_header("Content-Length", str(len(err_body)))
            self.end_headers()
            self.wfile.write(err_body)
        except Exception as e:
            if started:
                if is_streaming:
                    try:
                        err_payload = _legacy.json.dumps(
                            {"error": (str(e) or "upstream connection lost")[:500]}
                        ).encode()
                        self.wfile.write(b"data: " + err_payload + b"\n\n")
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except Exception:
                        pass
            else:
                try:
                    self.send_response(502)
                    self.end_headers()
                    self.wfile.write(str(e).encode())
                except Exception:
                    pass

    def do_DELETE(self):
        if self.path.startswith("/api/session/"):
            sid = self.path.split("/api/session/")[-1].split("?")[0]
            if sid:
                with _legacy._lock:
                    _legacy.clear_session(sid)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
                return
        if self.path.startswith("/api/watches/"):
            try:
                wid = int(self.path.rsplit("/",1)[-1])
                from proactive_daemon import delete_watch
                ok = delete_watch(wid)
                resp = _legacy.json.dumps({"ok": bool(ok)}).encode()
                self.send_response(200 if ok else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                resp = _legacy.json.dumps({"ok": False, "error": str(e)[:200]}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
        if self.path.startswith("/api/preferences/"):
            try:
                pid = int(self.path.rsplit("/",1)[-1])
                from context_mode_store import ContextModeStore
                with ContextModeStore("default") as _ps:
                    ok = _ps.delete_preference(pid)
                resp = _legacy.json.dumps({"ok": bool(ok)}).encode()
                self.send_response(200 if ok else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            except Exception as e:
                resp = _legacy.json.dumps({"ok": False, "error": str(e)[:200]}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
        self.send_response(404)
        self.end_headers()
        self.wfile.write(b'{"error":"Not found"}')

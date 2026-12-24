"""百炼语义加工客户端。实时与批量任务共用请求格式、模型输出解析规则和凭据来源。"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from ccnu_app.config import PipelineConfig

from .semantic_rules import _FENCED_JSON_RE


def _parse_json_object(text: str) -> dict:
    """容错解析模型返回的 JSON 对象（自动剥离偶发的 Markdown 代码块围栏）。"""
    s = (text or "").strip()
    m = _FENCED_JSON_RE.match(s)
    if m:
        s = m.group(1).strip()
    if not s.startswith("{"):
        start = s.find("{")
        end = s.rfind("}")
        if start != -1 and end > start:
            s = s[start : end + 1]
    parsed = json.loads(s)
    if not isinstance(parsed, dict):
        raise json.JSONDecodeError("Expected JSON object", s, 0)
    return parsed


def chat_payload(model: str, messages: list[dict], max_tokens: int) -> dict:
    """实时和批处理共用同一请求体。分片会写入磁盘，因此请求体只包含推理参数和正文。"""
    payload = {
        "model": model,
        "temperature": 0.1,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
        "messages": messages,
    }
    if model.lower().startswith("qwen"):
        payload["enable_thinking"] = False
    return payload


class BailianChatClient:
    """百炼实时对话。命令行试跑只可覆盖模型名，与自动流水线共用服务地址和密钥。"""

    def __init__(self, cfg: PipelineConfig, *, model: str | None = None, timeout: int = 90) -> None:
        self.model = model or cfg.m2_model
        self.api_base = cfg.dashscope_url.rstrip("/")
        self._api_key = cfg.dashscope_key(required=True)
        self.max_tokens = cfg.m2_max_tokens
        self.timeout = timeout

    def chat_json(self, messages: list[dict], *, retries: int = 4) -> tuple[dict, dict]:
        payload = chat_payload(self.model, messages, self.max_tokens)
        raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        endpoint = self.api_base if self.api_base.endswith("/chat/completions") else f"{self.api_base}/chat/completions"
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            t0 = time.perf_counter()
            try:
                req = urllib.request.Request(
                    endpoint,
                    data=raw_bytes,
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {self._api_key}",
                    },
                )
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                elapsed = time.perf_counter() - t0
                content = res["choices"][0]["message"]["content"]
                parsed = _parse_json_object(content)
                usage = res.get("usage") or {}
                cached_tok = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or usage.get("prompt_cache_hit_tokens") or 0)
                metrics = {
                    "elapsed_s": round(elapsed, 3),
                    "prompt_eval_count": int(usage.get("prompt_tokens") or 0),
                    "eval_count": int(usage.get("completion_tokens") or 0),
                    "cached_tokens": cached_tok,
                }
                return parsed, metrics
            except urllib.error.HTTPError as exc:
                last_err = exc
                if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    wait_s = float(retry_after) if (retry_after and retry_after.isdigit()) else min(20.0, 2.0 * (2**attempt))
                    time.sleep(wait_s)
                    continue
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", errors="replace").replace(self._api_key, "***")[:200]
                except Exception:
                    pass
                raise RuntimeError(f"云端 API HTTP {exc.code}：{detail}")
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError, IndexError) as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(min(15.0, 1.5 * (attempt + 1)))
        raise RuntimeError(f"云端 API 调用失败（重试 {retries} 次后）：{last_err}")


# 批量任务先上传分片，再提交并轮询任务。进度文件用于恢复，不包含访问密钥。
def _build_multipart_file_upload(file_path: Path, purpose: str = "batch") -> tuple[bytes, str]:
    """构造标准 multipart/form-data 上传请求体（纯标准库，零第三方依赖）。"""
    boundary = f"----CcnuKbBatch{uuid.uuid4().hex}"
    filename = file_path.name
    file_bytes = file_path.read_bytes()
    parts = [
        f"--{boundary}\r\n".encode("utf-8"),
        b'Content-Disposition: form-data; name="purpose"\r\n\r\n',
        purpose.encode("utf-8"),
        b"\r\n",
        f"--{boundary}\r\n".encode("utf-8"),
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode("utf-8"),
        b"Content-Type: application/jsonl\r\n\r\n",
        file_bytes,
        b"\r\n",
        f"--{boundary}--\r\n".encode("utf-8"),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class BailianBatchClient:
    """阿里云百炼异步批量推理客户端。"""

    def __init__(self, cfg: PipelineConfig, *, timeout: int = 300) -> None:
        # 仅上传、查询或下载时创建客户端。本地生成分片无需配置密钥。
        self._api_key = cfg.dashscope_key(required=True)
        self.base_url = cfg.dashscope_url.rstrip("/")
        self.timeout = timeout

    def _request_json(self, method: str, path: str, *, payload: dict | None = None) -> dict:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Authorization": f"Bearer {self._api_key}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").replace(self._api_key, "***")[:400]
            raise RuntimeError(f"百炼 Batch API {method} {path} 失败（HTTP {exc.code}）：{detail}") from exc

    def upload_batch_file(self, file_path: Path) -> dict:
        body, content_type = _build_multipart_file_upload(file_path, purpose="batch")
        req = urllib.request.Request(
            f"{self.base_url}/files",
            data=body,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": content_type,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").replace(self._api_key, "***")[:400]
            raise RuntimeError(f"百炼上传 Batch 文件失败（HTTP {exc.code}）：{detail}") from exc

    def create_batch(
        self,
        input_file_id: str,
        *,
        endpoint: str = "/v1/chat/completions",
        completion_window: str = "24h",
        description: str = "",
    ) -> dict:
        payload: dict = {
            "input_file_id": input_file_id,
            "endpoint": endpoint,
            "completion_window": completion_window,
        }
        if description:
            payload["metadata"] = {"ds_name": description[:64], "ds_description": description[:160]}
        return self._request_json("POST", "/batches", payload=payload)

    def get_batch(self, batch_id: str) -> dict:
        return self._request_json("GET", f"/batches/{batch_id}")

    def download_file(self, file_id: str, dest_path: Path) -> Path:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(
            f"{self.base_url}/files/{file_id}/content",
            headers={"Authorization": f"Bearer {self._api_key}"},
            method="GET",
        )
        tmp = dest_path.with_suffix(".jsonl.tmp")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp, tmp.open("wb") as out_f:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    out_f.write(chunk)
            # 只允许完整下载的结果在续跑时被复用。
            tmp.replace(dest_path)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").replace(self._api_key, "***")[:400]
            raise RuntimeError(f"百炼下载结果文件 {file_id} 失败（HTTP {exc.code}）：{detail}") from exc
        return dest_path


def _save_jobs(path: Path, state: dict) -> None:
    """先完整写入旁路文件，再替换任务表，避免中断时丢失已提交的任务 ID。"""
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def submit_batch_directory(
    client: BailianBatchClient,
    batch_dir: Path,
    *,
    completion_window: str = "24h",
    description_prefix: str = "ccnu-kb-m2",
) -> dict:
    """上传 batch_dir 中的全部未提交分片 JSONL 并创建百炼 Batch 任务，状态记录到 batch_jobs.json。"""
    manifest_path = batch_dir / "batch_manifest.json"
    if not manifest_path.exists():
        raise RuntimeError(f"找不到 {manifest_path}，请先执行 prepare 导出分片文件。")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    jobs_path = batch_dir / "batch_jobs.json"
    jobs_state = json.loads(jobs_path.read_text(encoding="utf-8")) if jobs_path.exists() else {"jobs": []}
    existing_by_file = {j["file"]: j for j in jobs_state.get("jobs", [])}

    files = manifest.get("files", [])
    if not files or len(files) != len(set(files)) or set(existing_by_file) - set(files):
        raise ValueError("Batch 分片清单为空、重复或与原任务表不一致")
    for fname in files:
        if fname in existing_by_file and existing_by_file[fname].get("batch_id"):
            continue
        fpath = batch_dir / fname
        print(f"[百炼 Batch] 正在上传 {fname}（{fpath.stat().st_size / (1024 * 1024):.2f} MB）...", flush=True)
        up = client.upload_batch_file(fpath)
        file_id = up["id"]
        desc = f"{description_prefix}-{fpath.stem}"
        task = client.create_batch(file_id, completion_window=completion_window, description=desc)
        job_rec = {
            "file": fname,
            "input_file_id": file_id,
            "batch_id": task["id"],
            "status": task.get("status", "submitted"),
            "output_file_id": task.get("output_file_id") or "",
            "error_file_id": task.get("error_file_id") or "",
            "request_counts": task.get("request_counts") or {},
        }
        existing_by_file[fname] = job_rec
        jobs_state["jobs"] = [existing_by_file[f] for f in manifest["files"] if f in existing_by_file]
        _save_jobs(jobs_path, jobs_state)
        print(f"[百炼 Batch] 已创建任务 {task['id']}（file_id={file_id}，status={job_rec['status']}）", flush=True)

    return jobs_state


def refresh_batch_status(client: BailianBatchClient, batch_dir: Path) -> dict:
    """刷新 batch_jobs.json 中所有百炼异步任务的状态与完成计数。"""
    jobs_path = batch_dir / "batch_jobs.json"
    if not jobs_path.exists():
        raise RuntimeError(f"找不到 {jobs_path}，请先提交 Batch 任务。")
    jobs_state = json.loads(jobs_path.read_text(encoding="utf-8"))
    for job in jobs_state.get("jobs", []):
        if job.get("status") in ("completed", "failed", "expired", "cancelled") and job.get("output_file_id"):
            continue
        info = client.get_batch(job["batch_id"])
        job["status"] = info.get("status", job.get("status", ""))
        job["output_file_id"] = info.get("output_file_id") or job.get("output_file_id") or ""
        job["error_file_id"] = info.get("error_file_id") or job.get("error_file_id") or ""
        job["request_counts"] = info.get("request_counts") or job.get("request_counts") or {}
    _save_jobs(jobs_path, jobs_state)
    return jobs_state


def wait_and_download_results(
    client: BailianBatchClient,
    batch_dir: Path,
    *,
    poll_interval_s: int = 30,
    timeout_seconds: int = 86400,
    wait: bool = True,
) -> list[Path]:
    """等待任务结束（或立即检查）并下载所有已完成分片的输出 JSONL 文件。"""
    # 用单调时钟计时，避免系统校时延长等待。超时后保留 batch_jobs.json，续跑复用原任务。
    deadline = time.monotonic() + timeout_seconds
    terminal = {"completed", "failed", "expired", "cancelled"}
    while True:
        state = refresh_batch_status(client, batch_dir)
        jobs = state.get("jobs", [])
        summary_str = " | ".join(
            f"{j['file']}:{j['status']}({j.get('request_counts', {}).get('completed', 0)}/{j.get('request_counts', {}).get('total', '?')})"
            for j in jobs
        )
        print(f"[百炼 Batch] 状态：{summary_str}", flush=True)
        if not wait or all(j.get("status") in terminal for j in jobs):
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("批处理等待超时，续跑将继续查询原任务")
        time.sleep(min(remaining, max(5, poll_interval_s)))

    out_dir = batch_dir / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    downloaded: list[Path] = []
    for job in state.get("jobs", []):
        out_id = job.get("output_file_id")
        if out_id:
            dest = out_dir / f"{Path(job['file']).stem}_output.jsonl"
            if not dest.exists():
                print(f"[百炼 Batch] 正在下载结果 {out_id} -> {dest.name}", flush=True)
                client.download_file(out_id, dest)
            downloaded.append(dest)
        err_id = job.get("error_file_id")
        if err_id:
            err_dest = out_dir / f"{Path(job['file']).stem}_errors.jsonl"
            if not err_dest.exists():
                client.download_file(err_id, err_dest)
    return downloaded

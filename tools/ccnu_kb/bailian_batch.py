"""阿里云百炼（DashScope OpenAI 兼容）Batch API 全自动客户端：上传分片、创建任务、轮询状态与下载回填。"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

DEFAULT_BAILIAN_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"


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
    """阿里云百炼 OpenAI 兼容 Batch API 客户端（5折异步批量推理）。"""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = DEFAULT_BAILIAN_BASE,
        timeout: int = 300,
    ) -> None:
        if not api_key:
            raise RuntimeError("未检测到 DASHSCOPE_API_KEY，请先设置环境变量。")
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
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
            detail = exc.read().decode("utf-8", errors="replace")[:400]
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
            detail = exc.read().decode("utf-8", errors="replace")[:400]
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

    def cancel_batch(self, batch_id: str) -> dict:
        return self._request_json("POST", f"/batches/{batch_id}/cancel")

    def download_file(self, file_id: str, dest_path: Path) -> Path:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(
            f"{self.base_url}/files/{file_id}/content",
            headers={"Authorization": f"Bearer {self._api_key}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp, dest_path.open("wb") as out_f:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    out_f.write(chunk)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
            raise RuntimeError(f"百炼下载结果文件 {file_id} 失败（HTTP {exc.code}）：{detail}") from exc
        return dest_path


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

    for fname in manifest.get("files", []):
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
        jobs_path.write_text(json.dumps(jobs_state, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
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
    jobs_path.write_text(json.dumps(jobs_state, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return jobs_state


def wait_and_download_results(
    client: BailianBatchClient,
    batch_dir: Path,
    *,
    poll_interval_s: int = 30,
    wait: bool = True,
) -> list[Path]:
    """等待任务结束（或立即检查）并下载所有已完成分片的输出 JSONL 文件。"""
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
        time.sleep(max(5, poll_interval_s))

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

import React, { useEffect, useState, useCallback } from "react";
import { useSearchParams } from "react-router-dom";
import { api } from "../api";

const LATE_RULE_COPY =
  "迟到帧规则（本单只听一种：拆开重开）：在片段册点选一段“已封口·索引已提交”的序号，" +
  "采集再送一帧并标明该序号时，这段会被拆开——帧数加一、索引回到“未提交”、环面撤下“已封口”，" +
  "之后按每段门槛继续送满才重新封口并提交索引。序号在本册不存在、或该段已被覆盖/已是空洞，一律拒绝：" +
  "帧数与索引不动，也不新开段；后挡不得用前挡的序号改前挡。";

export default function Ingest() {
  const [searchParams, setSearchParams] = useSearchParams();
  const [cams, setCams] = useState([]);
  const [cid, setCid] = useState(Number(searchParams.get("camera")) || 1);
  const [seqText, setSeqText] = useState(searchParams.get("seq") || "");
  const [last, setLast] = useState(null);
  const [ledger, setLedger] = useState([]);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);

  const loadLedger = useCallback(() => {
    api("/迟到账本").then(setLedger).catch(() => {});
  }, []);

  useEffect(() => {
    api("/机位").then((rows) => {
      setCams(rows);
      const qCam = Number(searchParams.get("camera"));
      if (qCam && rows.some((c) => c.id === qCam)) {
        setCid(qCam);
      } else if (rows[0]) {
        setCid(rows[0].id);
      }
    }).catch((e) => setErr(e.message));
    loadLedger();
    // 仅在首次挂载时承接片段册跳转参数
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // 从片段册“对这序号送迟到帧”跳来时，URL 变化同步到表单
  useEffect(() => {
    const qSeq = searchParams.get("seq");
    const qCam = Number(searchParams.get("camera"));
    if (qSeq !== null) setSeqText(qSeq);
    if (qCam) setCid(qCam);
  }, [searchParams]);

  const onCidChange = (v) => {
    setCid(v);
    const next = new URLSearchParams(searchParams);
    next.set("camera", String(v));
    setSearchParams(next, { replace: true });
  };

  const onSeqChange = (v) => {
    setSeqText(v);
    const next = new URLSearchParams(searchParams);
    if (v.trim() === "") next.delete("seq");
    else next.set("seq", v.trim());
    setSearchParams(next, { replace: true });
  };

  const push = async () => {
    setErr("");
    setBusy(true);
    try {
      const seq = seqText.trim() === "" ? null : Number(seqText.trim());
      if (seq !== null && (!Number.isInteger(seq) || seq < 1)) {
        throw new Error("序号要填册上的正整数；留空则按当前在写段平路送帧");
      }
      const seg = await api("/采集/送帧", {
        method: "POST",
        body: JSON.stringify({ camera_id: cid, seq }),
      });
      setLast(seg);
      loadLedger();
    } catch (e) {
      setErr(e.message);
      loadLedger();
    } finally {
      setBusy(false);
    }
  };

  const late = last?.late || null;

  return (
    <section className="sheet">
      <h2>采集</h2>
      <p className="rule-note">{LATE_RULE_COPY}</p>
      <div className="form-line">
        <select value={cid} onChange={(e) => onCidChange(Number(e.target.value))}>
          {cams.map((c) => (
            <option key={c.id} value={c.id}>{c.name} · {c.rec_state}</option>
          ))}
        </select>
        <label className="seq-mark">
          标明序号
          <input
            type="number"
            min="1"
            step="1"
            placeholder="留空＝普通送帧"
            value={seqText}
            onChange={(e) => onSeqChange(e.target.value)}
          />
        </label>
        <button onClick={push} disabled={busy}>
          {busy ? "送出中…" : "送入一帧"}
        </button>
      </div>
      {err && <p className="err">{err}</p>}
      {last && (
        <div className="last-push">
          <p>
            片段 {last.seq} 槽 {last.slot_no} · 已写 {last.frames} 帧 ·
            <span className={`tag tag-${last.state}`}>{last.state}</span>
            <span className={`tag tag-${last.index_state}`}>{last.index_state}</span>
          </p>
          {late && (
            <p className="late-verdict">
              <span className="tag tag-拆开重开">{late.verdict}</span>
              {late.message}
            </p>
          )}
        </div>
      )}
      <h3 className="ledger-title">迟到账本（本机复跑留痕）</h3>
      {ledger.length === 0 ? (
        <p className="muted">还没有迟到裁决记录。对已封口序号带序号送一帧后，这里会留下拆开记录。</p>
      ) : (
        <table>
          <thead>
            <tr><th>时间</th><th>机位</th><th>序号</th><th>槽</th><th>裁决</th><th>帧数</th><th>索引</th><th>理由</th></tr>
          </thead>
          <tbody>
            {ledger.map((e) => (
              <tr key={e.id}>
                <td className="mono">{e.created_at}</td>
                <td>{e.camera_name}</td>
                <td className="mono">{e.seq}</td>
                <td className="mono">{e.slot_no ?? "—"}</td>
                <td><span className={`tag tag-${e.verdict}`}>{e.verdict}</span></td>
                <td className="mono">{e.frames_before}→{e.frames_after}</td>
                <td className="mono">{e.index_before}→{e.index_after}</td>
                <td className="ledger-reason">{e.reason}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

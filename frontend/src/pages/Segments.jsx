import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../api";

export default function Segments() {
  const [rows, setRows] = useState([]);
  const [err, setErr] = useState("");
  const navigate = useNavigate();
  useEffect(() => {
    api("/片段").then(setRows).catch((e) => setErr(e.message));
  }, []);

  const sendLate = (s) => {
    navigate(`/ingest?camera=${s.camera_id}&seq=${s.seq}`);
  };

  return (
    <section className="sheet">
      <h2>片段册</h2>
      <p className="rule-note">
        点任意一段的“带序号送帧”，会跳到采集页并标明这个机位内序号；采集只按这一种迟到处理裁决（本单为拆开重开）。
      </p>
      {err && <p className="err">{err}</p>}
      <table>
        <thead>
          <tr><th>机位</th><th>序号</th><th>槽</th><th>帧</th><th>文件</th><th>索引</th><th>开写</th><th>封口</th><th></th></tr>
        </thead>
        <tbody>
          {rows.map((s) => (
            <tr key={s.id}>
              <td>{s.camera_name}</td>
              <td className="mono">{s.seq}</td>
              <td className="mono">{s.slot_no}</td>
              <td>{s.frames}</td>
              <td><span className={`tag tag-${s.state}`}>{s.state}</span></td>
              <td><span className={`tag tag-${s.index_state}`}>{s.index_state}</span></td>
              <td className="mono">{s.opened_at}</td>
              <td className="mono">{s.sealed_at || "—"}</td>
              <td className="row-actions">
                <button
                  className="ghost"
                  onClick={() => sendLate(s)}
                  title={`到采集页，对${s.camera_name}序号 ${s.seq} 送一帧并标明该序号`}
                >
                  带序号送帧
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}

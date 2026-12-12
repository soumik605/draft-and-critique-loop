import { useEffect, useRef, useState } from "react";
import { getExamples, getHealth, solveStream } from "./api.js";

const STOP_LABELS = {
  accepted: "Answer verified",
  max_rounds: "Stopped at the round limit",
  budget_exceeded: "Stopped at the budget limit",
  budget_would_exceed: "Stopped at the budget limit",
  timeout: "Timed out",
  recursion_limit: "Stopped at the round limit",
  error: "Something went wrong",
};

const PHASE_LABELS = {
  drafting: "Writing SQL…",
  running: "Running query…",
  reviewing: "Reviewing result…",
};

// Fold one streamed event into the list of rounds.
function applyEvent(rounds, e) {
  if (e.type === "round_started") {
    return [...rounds, { round: e.round, phase: "drafting", issues: [] }];
  }
  return rounds.map((r) => {
    if (r.round !== e.round) return r;
    switch (e.type) {
      case "draft_ready":
        return { ...r, sql: e.sql, rationale: e.rationale };
      case "exec_started":
        return { ...r, phase: "running" };
      case "exec_result":
        return { ...r, exec: e };
      case "judge_started":
        return { ...r, phase: "reviewing" };
      case "critique_done":
        return { ...r, phase: "done", score: e.score, accept: e.accept, issues: e.issues, summary: e.judge_summary };
      default:
        return r;
    }
  });
}

export default function App() {
  const [question, setQuestion] = useState("");
  const [examples, setExamples] = useState([]);
  const [health, setHealth] = useState(null);
  const [running, setRunning] = useState(false);
  const [rounds, setRounds] = useState([]);
  const [result, setResult] = useState(null);
  const [error, setError] = useState("");
  const abortRef = useRef(null);

  useEffect(() => {
    getHealth().then(setHealth).catch(() => setHealth({ status: "offline" }));
    getExamples().then(setExamples).catch(() => {});
  }, []);

  async function ask(q) {
    const text = q.trim();
    if (text.length < 3 || running) return;
    setQuestion(text);
    setRounds([]);
    setResult(null);
    setError("");
    setRunning(true);
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      await solveStream(
        text,
        (e) => {
          if (e.type === "run_finished") setResult(e);
          else setRounds((prev) => applyEvent(prev, e));
        },
        controller.signal
      );
    } catch (err) {
      if (err.name !== "AbortError") setError(err.message || "Could not reach the server.");
    } finally {
      setRunning(false);
      abortRef.current = null;
    }
  }

  return (
    <main>
      <header>
        <h1>Ask your data</h1>
        <p className="muted">
          Ask a question in plain English. An AI writes the SQL, runs it, checks the result and retries until it's right.
        </p>
        <HealthBadge health={health} />
      </header>

      <form
        onSubmit={(e) => {
          e.preventDefault();
          ask(question);
        }}
      >
        <input
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          placeholder="e.g. How many customers are in Germany?"
          disabled={running}
          autoFocus
        />
        {running ? (
          <button type="button" className="secondary" onClick={() => abortRef.current?.abort()}>
            Stop
          </button>
        ) : (
          <button type="submit" disabled={question.trim().length < 3}>
            Ask
          </button>
        )}
      </form>

      {examples.length > 0 && (
        <div className="examples">
          {examples.slice(0, 6).map((ex) => (
            <button key={ex.question} className="chip" disabled={running} onClick={() => ask(ex.question)}>
              {ex.question}
            </button>
          ))}
        </div>
      )}

      {error && <div className="card error">{error}</div>}
      {result && <Answer result={result} />}

      {rounds.length > 0 && (
        <section>
          <h2>{running ? "Working on it…" : "How it got there"}</h2>
          {rounds.map((r, i) => (
            <Round key={r.round} r={r} defaultOpen={i === rounds.length - 1 && !result?.accepted} />
          ))}
        </section>
      )}
    </main>
  );
}

function HealthBadge({ health }) {
  if (!health) return null;
  if (health.status === "offline") return <p className="badge bad">Backend offline</p>;
  return (
    <p className={`badge ${health.status === "ok" ? "" : "bad"}`}>
      {health.status === "ok" ? `Model: ${health.model}` : "Database missing: run seed_db.py"}
    </p>
  );
}

function Answer({ result }) {
  // The final SQL is the best round's SQL; show that round's rows.
  const best = [...result.rounds].reverse().find((r) => r.sql === result.final);
  const label = STOP_LABELS[result.stop_reason] || result.stop_reason;
  return (
    <div className="card">
      <div className={`status ${result.accepted ? "ok" : "warn"}`}>
        {result.accepted ? "✓ " : ""}
        {label}
        {!result.accepted && result.final && <span className="muted"> · showing the best attempt</span>}
      </div>
      {result.error && <p className="error-text">{result.error}</p>}
      {result.final && <pre>{result.final}</pre>}
      {best?.exec_ok && <ResultTable columns={best.columns} rows={best.preview} total={best.row_count} />}
      <p className="meta">
        {result.num_rounds} round{result.num_rounds === 1 ? "" : "s"} · {result.tokens_used.toLocaleString()} tokens · $
        {result.cost_usd.toFixed(4)}
      </p>
    </div>
  );
}

function Round({ r, defaultOpen }) {
  const status =
    r.phase !== "done"
      ? PHASE_LABELS[r.phase]
      : r.accept
        ? `Accepted · score ${Math.round(r.score)}/10`
        : `Score ${Math.round(r.score)}/10 · ${r.issues.length} issue${r.issues.length === 1 ? "" : "s"}`;

  return (
    <details className="card round" open={defaultOpen || r.phase !== "done"}>
      <summary>
        <strong>Round {r.round}</strong>
        <span className={r.phase === "done" ? (r.accept ? "ok" : "warn") : "muted"}>{status}</span>
      </summary>
      {r.sql && <pre>{r.sql}</pre>}
      {r.exec && !r.exec.ok && <p className="error-text">{r.exec.error}</p>}
      {r.exec?.ok && <p className="muted small">Query returned {r.exec.row_count} rows.</p>}
      {r.issues.length > 0 && (
        <ul className="issues">
          {r.issues.map((issue, i) => (
            <li key={i}>
              <span className={`sev ${issue.severity}`}>{issue.severity}</span> {issue.message}
            </li>
          ))}
        </ul>
      )}
      {r.summary && <p className="muted small">{r.summary}</p>}
    </details>
  );
}

function ResultTable({ columns, rows, total }) {
  if (!rows?.length) return <p className="muted small">No rows returned.</p>;
  return (
    <>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              {columns.map((c) => (
                <th key={c}>{c}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, i) => (
              <tr key={i}>
                {row.map((cell, j) => (
                  <td key={j}>{cell === null ? "—" : String(cell)}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {total > rows.length && (
        <p className="muted small">
          Showing {rows.length} of {total} rows.
        </p>
      )}
    </>
  );
}

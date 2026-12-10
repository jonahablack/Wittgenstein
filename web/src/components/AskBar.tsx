import { ArrowUp, Loader2 } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { cx } from "../lib";
import { useApp } from "../store";
import { ModelCapacity } from "./ModelCapacity";
import { ServerNotice } from "./ServerNotice";

const EXAMPLES: Record<string, string[]> = {
  asteria: [
    "What clearance margin must a Class R inspection unit meet before deployment?",
    "Are legacy units manufactured before 2025 exempt from the clearance margin?",
    "What clearance margin applies to Class S units, and who counts as a registered operator?",
  ],
  "fda-labels": [
    "What is the starting dose of metformin extended-release, and when should it not be started in kidney impairment?",
    "What is the amoxicillin dose for children with ear infections?",
    "Which drugs should not be combined with warfarin, and why?",
  ],
  "hipaa-privacy-rule": [
    "What counts as psychotherapy notes, and when is an authorization required to use them?",
    "When may a covered entity share health information with a family member involved in the patient's care?",
    "What is the maximum civil money penalty for a HIPAA privacy violation?",
  ],
  austen: [
    "Who does Lydia elope with?",
    "How did Elizabeth's opinion of Mr. Darcy change after she read his letter?",
    "What is the airspeed velocity of an unladen swallow?",
  ],
};

const DEFAULT_PROVIDERS: Record<string, boolean> = { extractive: true };

export function AskBar() {
  const ask = useApp((s) => s.ask);
  const run = useApp((s) => s.run);
  const corpusId = useApp((s) => s.corpusId);
  const corpora = useApp((s) => s.corpora);
  const setCorpus = useApp((s) => s.setCorpus);
  const provider = useApp((s) => s.provider);
  const setProvider = useApp((s) => s.setProvider);
  const counterfactual = useApp((s) => s.counterfactual);
  const setCounterfactual = useApp((s) => s.setCounterfactual);
  const providers = useApp((s) => s.config?.providers) ?? DEFAULT_PROVIDERS;
  const [q, setQ] = useState("");
  const ref = useRef<HTMLTextAreaElement>(null);
  const corpus = corpora.find((c) => c.corpus_id === corpusId);
  const ready = corpus?.status === "ready";
  const busy = run?.status === "running";

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "0px";
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
  }, [q]);

  const [hint, setHint] = useState<string>();
  // Why asking is blocked right now, if it is. Shown instead of a silent no-op.
  const blocked = !corpus
    ? "Choose a document first."
    : corpus.status === "loading"
      ? `“${corpus.title}” is still being prepared — this takes a few seconds.`
      : corpus.status === "error"
        ? `“${corpus.title}” couldn't be loaded${corpus.error ? `: ${corpus.error}` : "."} Choose another document.`
        : undefined;

  const submit = (text = q) => {
    const t = text.trim();
    const why = blocked ?? (t.length < 2 ? "Type a question first." : undefined);
    if (why) {
      setHint(why);
      return;
    }
    setHint(undefined);
    setQ(t);
    void ask(t);
  };

  const examples = EXAMPLES[corpusId ?? ""] ?? [];
  // Once a question is asked the bar becomes one line, as wide as the results below it.
  const compact = !!run;

  return (
    <div className={compact ? "" : "mx-auto max-w-3xl"}>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          submit();
        }}
        className={cx(
          "group relative border-b-2 border-ink-3 transition focus-within:border-ink",
          compact && "flex items-end gap-3",
        )}
      >
        <textarea
          ref={ref}
          rows={1}
          value={q}
          onChange={(e) => {
            setQ(e.target.value);
            setHint(undefined);
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              submit();
            }
          }}
          placeholder={ready ? `Ask about ${corpus?.title}…` : "Preparing the document…"}
          aria-label="Your question"
          className={cx(
            "block w-full resize-none bg-transparent px-1 text-ink placeholder:text-ink-4 focus:outline-none",
            compact ? "min-w-0 flex-1 py-2.5 text-[17px] leading-7" : "pt-4 pb-12 text-[15px] leading-6",
          )}
        />
        <div
          className={cx(
            "flex items-center gap-2",
            compact ? "shrink-0 pb-2" : "absolute inset-x-3 bottom-2.5",
          )}
        >
          <select
            value={corpusId ?? ""}
            onChange={(e) => setCorpus(e.target.value)}
            className={cx("h-8 max-w-[44%] truncate rounded-md border border-line-soft bg-surface-2 px-2 text-xs text-ink-2 sm:hidden", compact && "hidden")}
            aria-label="Document"
          >
            {corpora.map((c) => (
              <option key={c.corpus_id} value={c.corpus_id} disabled={c.status !== "ready"}>
                {c.title}
              </option>
            ))}
          </select>
          <select
            value={provider}
            onChange={(e) => setProvider(e.target.value)}
            className={cx("h-8 max-w-[34%] truncate rounded-md border border-line-soft bg-surface-2 px-2 text-xs text-ink-2 sm:hidden", compact && "hidden")}
            aria-label="Answer style"
          >
            {Object.entries(providers).map(([name, ok]) => (
              <option key={name} value={name} disabled={!ok}>
                {name === "extractive" ? "Quote" : name === "claude" ? "Claude" : name === "local" ? "Open model" : "OpenAI"}
              </option>
            ))}
          </select>
          {provider !== "extractive" && (
            <label
              className="flex h-8 cursor-pointer items-center gap-1.5 rounded-md px-1.5 text-xs text-ink-3 hover:text-ink-2"
              title="Ask the model again (up to 3 extra generations): with a value in the passages changed (does it follow the document or its memory?), and with fewer passages or another order (does the answer keep its substance?)"
            >
              <input
                type="checkbox"
                checked={counterfactual}
                onChange={(e) => setCounterfactual(e.target.checked)}
                className="size-3.5 accent-current"
              />
              Test the model
            </label>
          )}
          <span className={cx("hidden text-xs text-ink-4", !compact && "sm:block")}>
            {corpus?.units ? `${corpus.units.toLocaleString()} passages` : ""}
          </span>
          <button
            type="submit"
            aria-disabled={!ready || q.trim().length < 2}
            title={blocked ?? (q.trim().length < 2 ? "Type a question first" : "Ask")}
            className="ml-auto flex size-8 items-center justify-center rounded-lg bg-ink text-bg transition aria-disabled:opacity-30"
            aria-label="Ask"
          >
            {busy ? <Loader2 className="size-4 animate-spin" /> : <ArrowUp className="size-4" />}
          </button>
        </div>
      </form>
      {provider !== "extractive" && providers[provider] && <ModelCapacity provider={provider} />}
      {!compact && <ServerNotice className="mt-2 px-1" />}
      {hint && (
        <p role="status" className="mt-2 px-1 text-sm text-look">
          {hint}
        </p>
      )}
      {!run && examples.length > 0 && (
        <div className="mt-4 flex flex-wrap justify-center gap-2">
          {examples.map((x) => (
            <button
              key={x}
              onClick={() => submit(x)}
              disabled={!ready}
              className="text-left text-sm text-ink-2 underline decoration-line underline-offset-4 hover:decoration-ink-3 hover:text-ink disabled:opacity-40"
            >
              {x}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

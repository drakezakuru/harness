import { Fragment, isValidElement, memo, useEffect, useRef, useState, type ReactNode } from "react";
import { Check, Copy, FileCode2, ImageOff } from "lucide-react";
import { Highlight, type PrismTheme } from "prism-react-renderer";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { useI18n } from "../i18n";

// Token classes use the host theme's CSS variables, including after a live theme change.
const tokenTheme: PrismTheme = { plain: {}, styles: [] };
const plugins = [remarkGfm];
function CodeBlock({ code, language }: { code: string; language: string }) {
  const { t } = useI18n();
  const [feedback, setFeedback] = useState<"copied" | "failed" | null>(null);
  const reset = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(reset.current), []);
  async function copy() {
    try { await navigator.clipboard.writeText(code); setFeedback("copied"); }
    catch { setFeedback("failed"); }
    clearTimeout(reset.current); reset.current = setTimeout(() => setFeedback(null), 2400);
  }
  // Large pastes and unsupported formats stay readable without a costly grammar pass.
  return <div className="hc-code">
    <div className="hc-code-bar"><span><FileCode2 size={13} aria-hidden="true" />{language || t("text", "текст")}</span>
      <button type="button" aria-label={t("Copy code", "Скопировать код")} onClick={copy}>
        {feedback === "copied" ? <Check size={13} /> : <Copy size={13} />}<span aria-live="polite">{feedback === "copied" ? t("Copied", "Скопировано") : feedback === "failed" ? t("Select code to copy", "Выделите и скопируйте код") : t("Copy", "Копировать")}</span>
      </button>
    </div>
    {language && code.length <= 16000 ? <Highlight code={code} language={language} theme={tokenTheme}>
      {({ tokens, getTokenProps }) => <pre tabIndex={0}><code>{tokens.map((line, i) => <Fragment key={i}>
        {i > 0 && "\n"}{line.map((token, j) => <span key={j} {...getTokenProps({ token })} />)}
      </Fragment>)}</code></pre>}
    </Highlight> : <pre tabIndex={0}><code>{code}</code></pre>}
  </div>;
}
// Never create a link or a loading resource from message content, even for relative URLs.
function InertLink({ children }: { children?: ReactNode }) {
  const { t } = useI18n();
  return <span className="hc-link-text" title={t("Links are displayed as text in local chat", "В локальном чате ссылки отображаются как текст")}>{children}</span>;
}
function OmittedImage({ alt }: { alt?: string }) {
  const { t } = useI18n();
  return <span className="hc-image-note"><ImageOff size={13} aria-hidden="true" />{alt || t("Image omitted", "Изображение скрыто")}</span>;
}
const components: Components = {
  pre({ children }) {
    if (!isValidElement<{ children?: string; className?: string }>(children) || typeof children.props.children !== "string") return <pre>{children}</pre>;
    const language = /^language-([\w.+#-]+)/.exec(children.props.className ?? "")?.[1]?.toLowerCase() ?? "";
    return <CodeBlock code={children.props.children.replace(/\n$/, "")} language={language} />;
  },
  a: InertLink,
  img: OmittedImage,
  table: ({ children }) => <div className="hc-table-wrap"><table>{children}</table></div>,
};
export const MarkdownView = memo(function MarkdownView({ text }: { text: string }) {
  const { t } = useI18n();
  return <div className="hc-markdown"><ReactMarkdown skipHtml remarkPlugins={plugins} remarkRehypeOptions={{ footnoteLabel: t("Footnotes", "Сноски") }} components={components} urlTransform={() => undefined}>{text}</ReactMarkdown></div>;
});
export default MarkdownView;

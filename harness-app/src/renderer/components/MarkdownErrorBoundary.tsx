import { Component, type ReactNode } from "react";
import { useI18n } from "../i18n";

function UnformattedReply({ text }: { text: string }) {
  const { t } = useI18n();
  return <>
    <p role="status"><small>{t("Formatting is unavailable. You can continue chatting.", "Форматирование недоступно. Можно продолжать переписку.")}</small></p>
    <p className="hc-plain">{text}</p>
  </>;
}

export default class MarkdownErrorBoundary extends Component<{ text: string; children: ReactNode }, { failed: boolean }> {
  override state = { failed: false };
  // React.lazy caches a rejected import; remounting it would not retry the download.
  static getDerivedStateFromError() { return { failed: true }; }
  override render() { return this.state.failed ? <UnformattedReply text={this.props.text} /> : this.props.children; }
}

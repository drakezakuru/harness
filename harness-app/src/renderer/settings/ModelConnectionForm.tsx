import { useEffect, useId, useRef, useState } from "react";
import { RpcError, type DesktopClient } from "../api/client";
import { useI18n } from "../i18n";
import { profileFingerprint, useModelSetup } from "./modelSetup";

function cleanBaseUrl(value: string) {
  try {
    if (!/^https?:\/\/[^/]/i.test(value) || /[\s\\?#]/.test(value) || value.split("/")[2]?.includes("@")) return null;
    const url = new URL(value);
    const loopback = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
    return (url.protocol === "https:" || (url.protocol === "http:" && loopback)) && !url.username && !url.password
      ? url.href.replace(/\/+$/, "") : null;
  } catch { return null; }
}

const PROVIDERS = [
  { name: "Ollama", baseUrl: "http://localhost:11434/v1" },
  { name: "LM Studio", baseUrl: "http://localhost:1234/v1" },
  { name: "OpenAI", baseUrl: "https://api.openai.com/v1" },
  { name: "OpenRouter", baseUrl: "https://openrouter.ai/api/v1" },
];

type KeySelection = { id: string; name: string | null };
type TestResult = { reachable: boolean; statusCode?: number };
type Feedback = { kind: "saved" } | { kind: "test"; result: TestResult } | { kind: "error"; code: string };

export default function ModelConnectionForm({ client, supportsPaste = true }: { client: DesktopClient; supportsPaste?: boolean }) {
  const { t } = useI18n();
  const id = useId();
  const setup = useModelSetup();
  const [baseUrl, setBaseUrl] = useState("");
  const [model, setModel] = useState("");
  const [fallbackBaseUrl, setFallbackBaseUrl] = useState("");
  const [fallbackModel, setFallbackModel] = useState("");
  const [hasFallbackKeyFile, setHasFallbackKeyFile] = useState(false);
  const [fallbackSelection, setFallbackSelection] = useState<KeySelection | null>(null);
  const [clearFallbackKey, setClearFallbackKey] = useState(false);
  const [waitWindowS, setWaitWindowS] = useState("");
  const [configured, setConfigured] = useState(false);
  const [savedTarget, setSavedTarget] = useState("");
  const [keyFile, setKeyFile] = useState<{ present: boolean; name: string | null }>({ present: false, name: null });
  const [pendingKey, setPendingKey] = useState<KeySelection | null>(null);
  const [clearKey, setClearKey] = useState(false);
  const [loading, setLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [busy, setBusy] = useState(false);
  const pending = useRef(false);
  const pastedKey = useRef<HTMLInputElement>(null);
  const testedDraft = useRef<string | null>(null);
  const [feedback, setFeedback] = useState<Feedback | null>(null);

  function applyProfile(frame: Record<string, unknown>, afterSave = false) {
    const url = typeof frame.baseUrl === "string" ? frame.baseUrl : "";
    const name = typeof frame.model === "string" ? frame.model : "";
    const fbUrl = typeof frame.fallbackBaseUrl === "string" ? frame.fallbackBaseUrl : "";
    const fbModel = typeof frame.fallbackModel === "string" ? frame.fallbackModel : "";
    const waitVal = typeof frame.waitWindowS === "number" && frame.waitWindowS > 0 ? String(frame.waitWindowS) : "";
    setBaseUrl(url);
    setModel(name);
    setFallbackBaseUrl(fbUrl);
    setFallbackModel(fbModel);
    setHasFallbackKeyFile(frame.hasFallbackKeyFile === true);
    setFallbackSelection(null);
    setClearFallbackKey(false);
    setWaitWindowS(waitVal);
    setSavedTarget(profileFingerprint(frame));
    setConfigured(frame.configured === true || (afterSave && frame.configured !== false));
    setKeyFile({ present: frame.hasKeyFile === true, name: typeof frame.keyFileName === "string" ? frame.keyFileName : null });
    setPendingKey(null); setClearKey(false);
  }
  useEffect(() => {
    let live = true;
    setLoading(true); setLoadFailed(false); setFeedback(null);
    void client.invokeFrame("model.get").then(frame => {
      if (live) applyProfile(frame);
    }).catch(() => {
      if (live) { setFeedback({ kind: "error", code: "model_profile_load_failed" }); setLoadFailed(true); }
    }).finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [client, loadAttempt]);

  function dropDraftTest() { testedDraft.current = null; setFeedback(null); }

  async function perform(action: () => Promise<void>) {
    if (pending.current) return;
    pending.current = true; setBusy(true); setFeedback(null);
    try { await action(); }
    catch (error) {
      const code = error instanceof RpcError ? error.info.code : "failed";
      if (code === "model_key_selection_expired" || code === "model_profile_changed") {
        setPendingKey(null);
        setFallbackSelection(null);
        testedDraft.current = null;
      }
      setFeedback({ kind: "error", code });
    }
    finally { pending.current = false; setBusy(false); }
  }

  const url = cleanBaseUrl(baseUrl.trim());
  const name = model.trim();
  const fbUrlTrim = fallbackBaseUrl.trim();
  const fbModelTrim = fallbackModel.trim();
  const fbUrl = cleanBaseUrl(fbUrlTrim);
  const fbTarget = fbUrl !== null && fbModelTrim.length > 0;
  const fbValid = (!fbUrlTrim && !fbModelTrim) || fbTarget;
  const waitTrim = waitWindowS.trim();
  const waitNum = waitTrim === "" ? 0 : Number(waitTrim);
  const waitValid = waitTrim === "" || (Number.isFinite(waitNum) && waitNum >= 0 && waitNum <= 600);
  const valid = url !== null && name.length > 0 && fbValid && waitValid;
  async function connection(save: boolean) {
    if (!url || !name) return;
    let selection = pendingKey;
    const input = pastedKey.current;
    if (input?.value) {
      // Never place key text in React state, an attribute, a URL, browser storage, or a retryable draft.
      const stage = client.invokeFrame("model.stageKey", { modelKeyInput: input.value });
      input.value = "";
      setPendingKey(null);
      const frame = await stage;
      if (typeof frame.modelKeyId !== "string") throw new Error("Invalid credential staging response");
      selection = { id: frame.modelKeyId, name: null };
      setPendingKey(selection);
      setClearKey(false);
    }
    const params = { baseUrl: url, model: name, ...(selection ? { modelKeyId: selection.id } : clearKey ? { clearModelKey: true } : {}) };
    const draftId = JSON.stringify(params);
    const currentSnapshot = profileFingerprint({
      ...params, fallbackBaseUrl: fbUrl, fallbackModel: fbModelTrim, hasFallbackKeyFile, waitWindowS: waitNum,
    });
    const unchanged = configured && !selection && !clearKey && !fallbackSelection && !clearFallbackKey && savedTarget === currentSnapshot;
    if (save) {
      const passed = testedDraft.current === draftId || (unchanged && setup?.status?.tested === true);
      const frame = await client.invokeFrame("model.save", {
        ...params,
        ...(fbTarget ? {
          fallbackBaseUrl: fbUrl, fallbackModel: fbModelTrim,
          ...(fallbackSelection ? { fallbackModelKeyId: fallbackSelection.id } : clearFallbackKey ? { clearFallbackModelKey: true } : {}),
        } : {}),
        ...(waitNum > 0 ? { waitWindowS: waitNum } : {}),
      });
      applyProfile(frame, true);
      testedDraft.current = null;
      setup?.update({ configured: frame.configured !== false, tested: passed, fingerprint: profileFingerprint(frame) });
      setFeedback({ kind: "saved" });
    } else {
      testedDraft.current = null;
      const frame = await client.invokeFrame("model.test", params);
      if (typeof frame.reachable !== "boolean") throw new Error("Invalid model test response");
      const statusCode = typeof frame.statusCode === "number" && Number.isInteger(frame.statusCode) && frame.statusCode >= 100 && frame.statusCode < 600 ? frame.statusCode : undefined;
      if (frame.reachable) testedDraft.current = draftId;
      if (unchanged) {
        setup?.update({ configured: true, tested: frame.reachable, fingerprint: currentSnapshot });
      }
      setFeedback({ kind: "test", result: { reachable: frame.reachable, statusCode } });
    }
  }

  function errorMessage(code: string) {
    switch (code) {
      case "confirmation_required": return t("Canceled. The provider was not contacted and your changes were not saved.", "Отменено. Запрос провайдеру не отправлен, изменения не сохранены.");
      case "model_key_selection_expired":
      case "model_profile_changed": return t("The key selection expired or changed. Paste the key or choose its file again, then retry.", "Выбор ключа изменился или устарел. Вставьте ключ или снова выберите файл и повторите попытку.");
      case "invalid_model_key_input": return t("Paste only the API key, without quotes, spaces, or new lines.", "Вставьте только ключ API, без кавычек, пробелов и переносов строки.");
      case "invalid_model_key_file":
      case "model_key_file_changed": return t("Choose a readable, private key file (0600), or paste the API key instead.", "Выберите доступный приватный файл ключа (0600) или вставьте ключ API.");
      case "model_profile_load_failed": return t("Could not load the model profile. Retry or restart Sqwidix.", "Не удалось загрузить профиль модели. Повторите попытку или перезапустите Sqwidix.");
      case "model_key_storage_unavailable":
      case "model_key_write_failed":
      case "model_profile_write_failed":
      case "config_write_failed":
      case "model_profile_save_failed": return t("Could not save the model settings. Check the Sqwidix data folder permissions and retry.", "Не удалось сохранить настройки модели. Проверьте права на папку данных Sqwidix и повторите попытку.");
      case "invalid_wait_window": return t("Wait window must be between 0 and 600 seconds.", "Окно ожидания должно быть от 0 до 600 секунд.");
      case "invalid_model": return t("Enter a valid model ID.", "Укажите корректный ID модели.");
      case "invalid_model_url": return t("Enter a valid HTTPS provider URL (or HTTP for localhost).", "Укажите корректный HTTPS URL провайдера (или HTTP для localhost).");
      default: return t("The model action could not be completed. Check the provider settings or restart Sqwidix and retry.", "Действие не выполнено. Проверьте настройки провайдера или перезапустите Sqwidix и повторите попытку.");
    }
  }
  function testMessage(result: TestResult) {
    const code = result.statusCode;
    const status = code === undefined ? "" : ` (HTTP ${code})`;
    if (result.reachable) {
      return `${t("Catalog reached", "Каталог доступен")}${status}. ${t("Exact Model ID found.", "Точный ID модели найден.")}`;
    }
    if (code !== undefined && code >= 200 && code < 300) {
      return `${t("Catalog reached", "Каталог доступен")}${status}. ${t("Could not confirm the exact Model ID. Check the ID and catalog format.", "Точный ID модели не подтверждён. Проверьте ID и формат каталога.")}`;
    }
    const reason = code === 401 || code === 403
      ? t("Check whether the API key is valid for this provider.", "Проверьте, подходит ли ключ API этому провайдеру.")
      : code === 404 ? t("Check the provider’s base URL, including its version path.", "Проверьте базовый URL провайдера, включая путь к версии API.")
        : code === 429 ? t("Check the provider’s quota and request rate before retrying.", "Проверьте квоту и частоту запросов перед повтором.")
          : code === undefined ? t("Check the URL, network connection, and provider availability.", "Проверьте URL, сеть и доступность провайдера.")
            : t("Check the provider’s status and API settings before retrying.", "Проверьте статус и настройки API провайдера перед повтором.");
    return `${t("Catalog unavailable", "Каталог недоступен")}${status}. ${reason}`;
  }
  const keyLabel = pendingKey ? pendingKey.name ?? t("Pasted key ready to save", "Вставленный ключ готов к сохранению") : !clearKey && keyFile.present
    ? keyFile.name ?? t("Private API key saved by Sqwidix", "Sqwidix сохранил приватный ключ API") : t("No key selected", "Ключ не выбран");
  const failed = feedback?.kind === "error" || (feedback?.kind === "test" && !feedback.result.reachable);
  return <div className="sx-stack sx-model-connection">
    <h4 className="sx-subtitle">{t("Provider connection", "Подключение провайдера")}</h4>
    <p className="sx-detail">{t("This profile is used for real cycles. Test checks the provider’s model list without sending project files or a prompt. Save does not contact the provider.", "Этот профиль используется в реальных циклах. Проверка запрашивает список моделей без отправки файлов проекта или запроса к модели. Сохранение не обращается к провайдеру.")}</p>
    {loading && <p role="status">{t("Loading model profile…", "Загрузка профиля модели…")}</p>}
    {loadFailed && <div><button type="button" className="sx-button" onClick={() => setLoadAttempt(n => n + 1)}>{t("Retry loading profile", "Повторить загрузку профиля")}</button></div>}
    {!loading && !loadFailed && <form autoComplete="off" className="sx-card sx-stack" onSubmit={event => {
      event.preventDefault(); if (valid) void perform(() => connection(true));
    }}>
      <p className="sx-detail">{configured ? t("Model configured", "Модель настроена") : t("No saved model yet", "Профиль модели ещё не сохранён")}</p>
      <div className="sx-s-row"><label htmlFor={`${id}-provider`}>{t("Provider preset", "Шаблон провайдера")}</label><select id={`${id}-provider`} className="sx-s-input" disabled={busy} value={PROVIDERS.find(p => p.baseUrl === url)?.baseUrl ?? ""} onChange={e => {
        const preset = e.currentTarget.value;
        setBaseUrl(preset);
        setModel("");
        setPendingKey(null);
        setClearKey(keyFile.present);
        if (pastedKey.current) pastedKey.current.value = "";
        dropDraftTest();
      }}>
        <option value="">{t("Custom", "Свой адрес")}</option>
        {PROVIDERS.map(provider => <option key={provider.baseUrl} value={provider.baseUrl}>{provider.name}</option>)}
      </select></div>
      <div className="sx-s-row"><label htmlFor={`${id}-url`}>{t("Base URL", "Базовый URL")}</label><input id={`${id}-url`} type="url" autoComplete="off" required maxLength={2048} className="sx-s-input" disabled={busy} aria-invalid={Boolean(baseUrl && !url) || undefined} value={baseUrl} onChange={e => { setBaseUrl(e.currentTarget.value); dropDraftTest(); }} /></div>
      {baseUrl && !url && <p className="sx-detail">{t("Use an HTTPS API URL, or HTTP for a provider running on this device. Do not include credentials or a query string.", "Используйте URL API с HTTPS или HTTP для провайдера на этом устройстве. Не включайте ключи и параметры запроса в URL.")}</p>}
      <div className="sx-s-row"><label htmlFor={`${id}-model`}>{t("Model ID", "ID модели")}</label><input id={`${id}-model`} type="text" autoComplete="off" required maxLength={256} className="sx-s-input" disabled={busy} value={model} onChange={e => { setModel(e.currentTarget.value); dropDraftTest(); }} /></div>
      {supportsPaste && <><div className="sx-s-row"><label htmlFor={`${id}-key`}>{t("Paste API key", "Вставить ключ API")}</label><input id={`${id}-key`} type="password" autoComplete="new-password" spellCheck={false} maxLength={8192} className="sx-s-input" disabled={busy} ref={pastedKey} onInput={dropDraftTest} aria-describedby={`${id}-key-hint`} /></div>
        <p id={`${id}-key-hint`} className="sx-detail">{t("Get a key from your provider. Sqwidix creates a private file only when you save and approve. Leave this blank if your provider needs no key.", "Получите ключ у провайдера. Sqwidix создаст приватный файл только после подтверждения сохранения. Если ключ не нужен, оставьте поле пустым.")}</p></>}
      <div className="sx-s-row">
        <div><span>{t("API key", "Ключ API")}</span><p className="sx-detail">{keyLabel}</p></div>
        <button type="button" className="sx-button" disabled={busy} onClick={() => void perform(async () => {
          const picked = await client.invokeFrame("model.pickKey");
          if (typeof picked.modelKeyId === "string") {
            if (pastedKey.current) pastedKey.current.value = "";
            dropDraftTest();
            setPendingKey({ id: picked.modelKeyId, name: typeof picked.keyFileName === "string" ? picked.keyFileName : null });
            setClearKey(false);
          }
        })}>{t("Choose key file", "Выбрать файл ключа")}</button>
        {(!clearKey && (keyFile.present || pendingKey)) && <button type="button" className="sx-button" disabled={busy} onClick={() => {
          if (pastedKey.current) pastedKey.current.value = "";
          setPendingKey(null); setClearKey(keyFile.present); dropDraftTest();
        }}>{t("Remove key from profile", "Убрать ключ из профиля")}</button>}
        {clearKey && <button type="button" className="sx-button" disabled={busy} onClick={() => { setClearKey(false); dropDraftTest(); }}>{t("Keep saved key", "Оставить сохранённый ключ")}</button>}
      </div>
      <details className="sx-stack">
        <summary>{t("Advanced / Reliability", "Дополнительно / Надёжность")}</summary>
      <div className="sx-s-row"><label htmlFor={`${id}-wait`}>{t("Wait window (s)", "Окно ожидания (сек)")}</label><input id={`${id}-wait`} type="number" min={0} max={600} step={1} className="sx-s-input" disabled={busy} value={waitWindowS} placeholder="0" onChange={e => { setWaitWindowS(e.currentTarget.value); dropDraftTest(); }} /></div>
      <div className="sx-s-row"><label htmlFor={`${id}-fb-url`}>{t("Fallback Base URL (optional)", "Резервный Base URL (опционально)")}</label><input id={`${id}-fb-url`} type="url" autoComplete="off" maxLength={2048} className="sx-s-input" disabled={busy} value={fallbackBaseUrl} onChange={e => { setFallbackBaseUrl(e.currentTarget.value); setFallbackSelection(null); dropDraftTest(); }} /></div>
      <div className="sx-s-row"><label htmlFor={`${id}-fb-model`}>{t("Fallback Model ID (optional)", "Резервный ID модели (опционально)")}</label><input id={`${id}-fb-model`} type="text" autoComplete="off" maxLength={256} className="sx-s-input" disabled={busy} value={fallbackModel} onChange={e => { setFallbackModel(e.currentTarget.value); setFallbackSelection(null); dropDraftTest(); }} /></div>
        <div className="sx-s-row">
          <div><span>{t("Fallback API key", "Резервный ключ API")}</span><p className="sx-detail">{
            fallbackSelection?.name ?? (!clearFallbackKey && hasFallbackKeyFile
              ? t("Fallback key saved", "Резервный ключ сохранён") : t("No key selected", "Ключ не выбран"))
          }</p></div>
          <button type="button" className="sx-button" disabled={busy || !fbTarget} onClick={() => void perform(async () => {
            const picked = await client.invokeFrame("model.pickKey", { pickFallbackKey: true });
            if (typeof picked.modelKeyId === "string") {
              setFallbackSelection({ id: picked.modelKeyId, name: typeof picked.keyFileName === "string" ? picked.keyFileName : null });
              setClearFallbackKey(false);
              setFeedback(null);
            }
          })}>{t("Choose fallback key file", "Выбрать файл резервного ключа")}</button>
          {!clearFallbackKey && (hasFallbackKeyFile || fallbackSelection) && <button type="button" className="sx-button" disabled={busy} onClick={() => {
            setFallbackSelection(null); setClearFallbackKey(hasFallbackKeyFile); setFeedback(null);
          }}>{t("Remove fallback key", "Убрать резервный ключ")}</button>}
        </div>
      </details>
      <div className="sx-s-row">
        <button type="button" className="sx-button" disabled={busy || !valid} onClick={() => void perform(() => connection(false))}>{t("Test model", "Проверить модель")}</button>
        <button type="submit" className="sx-button sx-primary" disabled={busy || !valid}>{t("Save model", "Сохранить модель")}</button>
      </div>
    </form>}
    {busy && <p role="status">{t("Working…", "Выполнение…")}</p>}
    {feedback && <p role={failed ? "alert" : "status"}>{feedback.kind === "error" ? errorMessage(feedback.code)
      : feedback.kind === "test" ? testMessage(feedback.result) : t("Model profile saved.", "Профиль модели сохранён.")}</p>}
  </div>;
}

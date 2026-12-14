const SEARCH_URL = "/api/public/search";
const form = document.querySelector("#search-form");
const input = document.querySelector("#query");
const submitButton = document.querySelector("#submit");
const notice = document.querySelector("#notice");
const results = document.querySelector("#results");
const resultCount = document.querySelector("#result-count");

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function allowedVideoUrl(value) {
  try {
    const url = new URL(value);
    const host = url.hostname.toLowerCase();
    return url.protocol === "https:" && (host === "tiktok.com" || host.endsWith(".tiktok.com")) ? url.href : null;
  } catch { return null; }
}

function render(payload) {
  results.replaceChildren();
  resultCount.textContent = `${payload.count} из ${payload.limit} максимум`;
  if (!payload.results.length) {
    results.append(el("p", "muted", "Совпадений в текущем корпусе не найдено."));
    return;
  }
  for (const item of payload.results) {
    const card = el("article", "video-card");
    card.append(el("h3", "", item.description || "Видео TikTok без описания"));
    if (item.published_at) card.append(el("p", "video-meta", `Дата публикации: ${item.published_at}`));
    const matched = (item.matched_in || []).map(value => value === "description" ? "описание" : "текст комментария").join(", ");
    if (matched) card.append(el("p", "video-meta", `Совпадение: ${matched}`));
    const link = allowedVideoUrl(item.url);
    if (link) {
      const anchor = el("a", "video-link", "Открыть публичное видео на TikTok ↗");
      anchor.href = link;
      anchor.target = "_blank";
      anchor.rel = "noopener noreferrer";
      card.append(anchor);
    }
    if (item.comment_snippets && item.comment_snippets.length) {
      const details = el("details", "comment-details");
      details.append(el("summary", "", `Совпавшие публичные комментарии (${item.comment_snippets.length})`));
      const snippets = el("ul", "comments");
      for (const text of item.comment_snippets) snippets.append(el("li", "", text));
      details.append(snippets);
      card.append(details);
    }
    results.append(card);
  }
}

async function search(query) {
  const params = new URLSearchParams({ q: query, limit: "20" });
  const response = await fetch(`${SEARCH_URL}?${params.toString()}`, { method: "GET", cache: "no-store" });
  let payload;
  try { payload = await response.json(); }
  catch { throw new Error("Сервер вернул некорректный ответ."); }
  if (!response.ok) throw new Error(payload.error || `Ошибка поиска (${response.status}).`);
  return payload;
}

form.addEventListener("submit", async event => {
  event.preventDefault();
  const query = input.value.trim();
  if (query.length < 2 || query.length > 120) {
    notice.textContent = "Запрос должен содержать от 2 до 120 символов.";
    return;
  }
  submitButton.disabled = true;
  notice.textContent = "Поиск только по уже собранному корпусу…";
  resultCount.textContent = "";
  try {
    const payload = await search(query);
    render(payload);
    notice.textContent = "Поиск завершён. Он не запускает сбор новых данных.";
  } catch (error) {
    results.replaceChildren(el("p", "warning", error.message));
    notice.textContent = "";
  } finally {
    submitButton.disabled = false;
  }
});

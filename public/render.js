import { Marked } from './vendor/marked.js';
import DOMPurify from './vendor/purify.js';
import { renderDiagram } from './diagrams.js';
const escapeHTML = value => value.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const markdownOptions = { gfm: true, breaks: true, renderer: {
  html: ({ text }) => escapeHTML(text),
  image: ({ text }) => escapeHTML(text || ''),
} };
const markdownParser = new Marked(markdownOptions);

/** Read a single-line proof written by Investigation.answer, including older unpadded backtick spans. */
function proofLine(line, sources) {
  // An opened source contains up to 9000 characters plus Markdown delimiters.
  if (line.length > 27032) return null;
  const end = /(`+) \[(S\d+)\]$/.exec(line);
  const source = end && sources.get(end[2]);
  if (!source?.text || !line.startsWith('`')) return null;
  const body = line.slice(0, end.index + end[1].length);
  const leading = /^`+/.exec(body)[0].length;
  for (let width = 1; width <= Math.min(leading, end[1].length); width++) {
    const quote = body.slice(width, -width);
    if (!quote || !source.text.includes(quote)) continue;
    const runs = quote.match(/`+/g) || [];
    if (width === 1 + runs.reduce((max, run) => Math.max(max, run.length), 0)) return {quote, source};
  }
  return null;
}

/** Parse verified proof lines before Markdown interprets a run of backticks as a code fence. */
function answerParser(sources) {
  const parser = new Marked(markdownOptions);
  parser.use({ extensions: [{
    name: 'sourceExcerpt', level: 'block',
    tokenizer(src) {
      if (!src.startsWith('`')) return;
      const line = src.split('\n', 1)[0];
      const proof = proofLine(line, sources);
      if (proof) return { type: 'sourceExcerpt', raw: line + (src.length > line.length ? '\n' : ''), ...proof };
    },
    renderer({quote, source}) {
      const doc = /(?:\.(?:md|mdx|markdown|mdown)|(?:^|\/)readme)$/i.test(source.path);
      const codeExample = doc && markdownParser.lexer(source.text).some(token => token.type === 'code' && token.text.includes(quote));
      const content = doc && !codeExample
        ? markdownParser.parseInline(quote.replace(/^ {0,3}#{1,6}\s+/, ''))
        : '<code>' + escapeHTML(quote) + '</code>';
      return '<blockquote><p>' + content + ' [' + escapeHTML(source.id) + ']</p></blockquote>\n';
    },
  }] });
  return parser;
}

// Parse Markdown, sanitize it, then decorate only text outside code and links.
// Never strip quotes, parentheses or backslashes from model output.
export function renderAnswer(container, answer, sources = [], onCitation = () => {}, markdown = true) {
  container.replaceChildren();
  container.classList.toggle('markdown-body', markdown);
  const text = typeof answer === 'string' ? answer : '';
  const byId = new Map(sources.map(source => [source.id, source]));
  if (markdown) {
    const parser = byId.size ? answerParser(byId) : markdownParser;
    const fragment = DOMPurify.sanitize(parser.parse(text), {
      RETURN_DOM_FRAGMENT: true,
      ALLOWED_TAGS: ['p','br','h1','h2','h3','h4','h5','h6','strong','em','del','blockquote','ul','ol','li','pre','code','hr','a','table','thead','tbody','tr','th','td'],
      ALLOWED_ATTR: ['href','title','start','align','class'],
      ALLOW_DATA_ATTR: false,
    });
    container.append(fragment);
    for (const code of container.querySelectorAll('pre > code.language-mermaid')) {
      void renderDiagram(code);
    }
    for (const link of container.querySelectorAll('a')) {
      const href = link.getAttribute('href') || '';
      if (!/^https?:\/\//i.test(href)) link.removeAttribute('href');
      else { link.target = '_blank'; link.rel = 'noopener noreferrer'; }
    }
  } else container.textContent = text;
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) {
    if (!walker.currentNode.parentElement.closest('code, pre, a')) nodes.push(walker.currentNode);
  }
  for (const node of nodes) {
    if (!/\[S\d+\]/.test(node.data)) continue;
    const fragment = document.createDocumentFragment();
    for (const part of node.data.split(/(\[S\d+\])/g)) {
      const id = part.slice(1, -1);
      const source = byId.get(id);
      if (/^\[S\d+\]$/.test(part) && source) {
        const button = document.createElement('button');
        const range = source.start === source.end ? source.start : `${source.start}–${source.end}`;
        const file = source.path.split('/').pop();
        button.type = 'button';
        button.className = 'citation';
        button.dataset.sourceId = id;
        button.textContent = `${part} ${file}:${range}`;
        button.title = `${source.path} · 来源片段第 ${range} 行`;
        button.setAttribute('aria-label', `查看来源 ${id}，${button.title}`);
        button.addEventListener('click', () => onCitation(id)); fragment.append(button);
      } else fragment.append(document.createTextNode(part));
    }
    node.replaceWith(fragment);
  }
}

export function renderExcerpt(container, path, text) {
  if (/\.(md|markdown|mdown|mdx)$/i.test(path)) {
    renderAnswer(container, text);
  } else {
    container.classList.remove('markdown-body');
    const pre = document.createElement('pre');
    pre.textContent = text;
    container.replaceChildren(pre);
  }
}

let renderer;
const images = new Map();

/** Load the offline renderer on the first diagram; keep unreadable diagrams as source text. */
function renderingFrame() {
  if (!renderer) renderer = new Promise((resolve, reject) => {
    const frame = document.createElement('iframe');
    frame.className = 'diagram-renderer';
    frame.tabIndex = -1;
    frame.setAttribute('aria-hidden', 'true');
    frame.setAttribute('sandbox', 'allow-scripts');
    frame.src = '/mermaid-frame.html';
    const timer = setTimeout(fail, 30000);
    function fail() {
      clearTimeout(timer);
      frame.remove();
      renderer = undefined;
      reject(new Error('Diagram renderer unavailable'));
    }
    frame.addEventListener('error', fail, {once: true});
    frame.addEventListener('load', () => {
      clearTimeout(timer);
      resolve(frame);
    }, {once: true});
    document.body.append(frame);
  });
  return renderer;
}

/** Share identical renders across chat redraws. Only inert SVG images enter the answer DOM. */
function diagramImage(source) {
  if (images.has(source)) return images.get(source);
  const result = renderingFrame().then(frame => new Promise((resolve, reject) => {
    const channel = new MessageChannel();
    const finish = svg => {
      clearTimeout(timer);
      channel.port1.close();
      if (typeof svg === 'string') resolve('data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg));
      else reject(new Error('Diagram unavailable'));
    };
    const timer = setTimeout(() => finish(null), 30000);
    channel.port1.onmessage = event => finish(event.data?.svg);
    frame.contentWindow.postMessage(source, '*', [channel.port2]);
  }));
  if (images.size >= 20) images.delete(images.keys().next().value);
  images.set(source, result);
  result.catch(() => { if (images.get(source) === result) images.delete(source); });
  return result;
}

/** Replace Mermaid fences individually; keep their original Markdown code block on failure. */
export async function renderDiagram(code) {
  const pre = code.parentElement;
  const source = code.textContent.trim();
  try {
    if (!source || source.length > 16000) throw new Error('Invalid size');
    const image = document.createElement('img');
    image.className = 'answer-diagram';
    image.alt = source.match(/^\s*accTitle:\s*(.+)$/m)?.[1] || 'Mermaid 图表';
    image.src = await diagramImage(source);
    await image.decode();
    pre.replaceWith(image);
  } catch {
    const description = document.createElement('small');
    description.textContent = '图表未能显示，以下为原始图表代码。';
    pre.before(description);
  }
}

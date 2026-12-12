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

/** Show the same inert image at a readable size. Magnification keeps the current centre in view. */
function openViewer(original) {
  const dialog = document.createElement('dialog');
  dialog.className = 'diagram-viewer';
  dialog.setAttribute('aria-label', original.alt);
  dialog.innerHTML = `
    <div class="diagram-controls">
      <button type="button" data-out aria-label="缩小" title="缩小">−</button>
      <button type="button" data-reset aria-label="恢复原始大小" title="恢复原始大小"></button>
      <button type="button" data-in aria-label="放大" title="放大">+</button>
      <button type="button" data-fit aria-label="适应窗口" title="适应窗口">
        <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M3 8V3h5m4 0h5v5m0 4v5h-5m-4 0H3v-5"/></svg>
      </button>
      <button type="button" data-close autofocus aria-label="关闭图表" title="关闭图表 (Esc)">
        <svg viewBox="0 0 20 20" aria-hidden="true"><path d="m5 5 10 10M15 5 5 15"/></svg>
      </button>
    </div>
    <div class="diagram-viewport" tabindex="0" role="region" aria-label="图表，可拖动或用方向键滚动"></div>`;
  const viewport = dialog.querySelector('.diagram-viewport');
  const image = original.cloneNode();
  image.draggable = false;
  viewport.append(image);
  document.body.append(dialog);
  dialog.addEventListener('close', () => dialog.remove(), {once:true});
  dialog.onclick = event => { if (event.target === dialog) dialog.close(); };
  dialog.querySelector('[data-close]').onclick = () => dialog.close();
  dialog.showModal();

  const width = original.naturalWidth, height = original.naturalHeight;
  const minus = dialog.querySelector('[data-out]'), plus = dialog.querySelector('[data-in]');
  const reset = dialog.querySelector('[data-reset]');
  const fit = () => Math.min((viewport.clientWidth - 40) / width, (viewport.clientHeight - 40) / height, 1);
  let scale = 1;
  function zoom(next, initial = false) {
    const x = (viewport.scrollLeft + viewport.clientWidth / 2) / viewport.scrollWidth;
    const y = (viewport.scrollTop + viewport.clientHeight / 2) / viewport.scrollHeight;
    const minimum = Math.min(fit(), .25);
    scale = Math.max(minimum, Math.min(next, 4));
    image.width = Math.round(width * scale);
    image.height = Math.round(height * scale);
    reset.textContent = Math.round(scale * 100) + '%';
    minus.disabled = scale <= minimum;
    plus.disabled = scale >= 4;
    viewport.scrollLeft = initial ? 0 : x * viewport.scrollWidth - viewport.clientWidth / 2;
    viewport.scrollTop = initial ? 0 : y * viewport.scrollHeight - viewport.clientHeight / 2;
  }
  minus.onclick = () => zoom(scale / 1.25);
  plus.onclick = () => zoom(scale * 1.25);
  reset.onclick = () => zoom(1);
  dialog.querySelector('[data-fit]').onclick = () => zoom(fit());
  zoom(fit(), true);

  // Touch devices already provide native two-axis scrolling.
  let drag;
  viewport.onpointerdown = event => {
    if (event.pointerType !== 'mouse' || event.button !== 0) return;
    drag = {x: event.clientX + viewport.scrollLeft, y: event.clientY + viewport.scrollTop};
    viewport.setPointerCapture(event.pointerId);
  };
  viewport.onpointermove = event => {
    if (!drag) return;
    viewport.scrollTo(drag.x - event.clientX, drag.y - event.clientY);
  };
  viewport.onlostpointercapture = () => { drag = null; };
}

/** Keep labels legible even when only the beginning of the chart fits in the answer. */
function preview(image, source) {
  const button = document.createElement('button');
  button.className = 'diagram-preview';
  button.type = 'button';
  button.setAttribute('aria-label', '放大查看' + image.alt);
  button.title = '放大查看图表';
  button.style.setProperty('--diagram-min', Math.round(image.naturalWidth * .78) + 'px');
  button.innerHTML = `
    <span class="diagram-crop"></span>
    <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M12 3h5v5m0-5-6 6M8 17H3v-5m0 5 6-6"/></svg>
    <span class="diagram-more">查看完整图</span>`;
  button.firstElementChild.append(image);
  // Wide top-down trees usually begin near the centre, horizontal flows at one edge.
  const direction = source.match(/^\s*(?:flowchart|graph)\s+(LR|RL|TD|TB|BT)\b/im)?.[1].toUpperCase();
  if (direction) button.firstElementChild.dataset.direction = direction;
  button.onclick = () => openViewer(image);
  return button;
}

const previewSize = new ResizeObserver(entries => {
  for (const {target: crop} of entries) {
    const image = crop.firstElementChild;
    const wide = image.offsetWidth > crop.clientWidth + 1;
    const tall = image.offsetHeight > crop.clientHeight + 1;
    crop.classList.toggle('crop-x', wide);
    crop.classList.toggle('crop-y', tall);
    crop.parentElement.classList.toggle('is-cropped', wide || tall);
  }
});

/** Replace Mermaid fences individually; keep their original Markdown code block on failure. */
export async function renderDiagram(code) {
  const pre = code.parentElement;
  const source = code.textContent.trim();
  try {
    if (!source || source.length > 16000) throw new Error('Invalid size');
    pre.classList.add('diagram-pending');
    const image = document.createElement('img');
    image.className = 'answer-diagram';
    image.alt = source.match(/^\s*accTitle:\s*(.+)$/m)?.[1] || 'Mermaid 图表';
    image.src = await diagramImage(source);
    await image.decode();
    const button = preview(image, source);
    pre.replaceWith(button);
    previewSize.observe(button.firstElementChild);
  } catch {
    pre.classList.remove('diagram-pending');
    const description = document.createElement('small');
    description.textContent = '图表未能显示，以下为原始图表代码。';
    pre.before(description);
  }
}

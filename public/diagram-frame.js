/* Runs in an opaque-origin frame. Only the parent may supply diagram text. */
mermaid.initialize({startOnLoad: false, securityLevel: 'strict', htmlLabels: false,
  flowchart: {htmlLabels: false}, suppressErrorRendering: true, maxTextSize: 16000, maxEdges: 300});
let diagramId = 0;
window.addEventListener('message', async event => {
  const port = event.ports[0];
  if (event.source !== parent || !port) return;
  try {
    const source = event.data;
    if (typeof source !== 'string' || source.length > 16000 || /^\s*---|%%\s*\{/m.test(source)) {
      throw new Error('Invalid diagram');
    }
    const {svg} = await mermaid.render('diagram-' + ++diagramId, source);
    // Give the exported image its natural dimensions, independent of the frame viewport.
    const doc = new DOMParser().parseFromString(svg, 'image/svg+xml');
    const root = doc.documentElement;
    if (root.localName !== 'svg') throw new Error('Invalid SVG');
    const [, , width, height] = root.getAttribute('viewBox').split(/[\s,]+/).map(Number);
    if (!(width > 0 && height > 0)) throw new Error('Invalid viewBox');
    root.setAttribute('width', String(Math.ceil(width)));
    root.setAttribute('height', String(Math.ceil(height)));
    port.postMessage({svg: new XMLSerializer().serializeToString(root)});
  } catch {
    port.postMessage({error: true});
  } finally {
    port.close();
  }
});

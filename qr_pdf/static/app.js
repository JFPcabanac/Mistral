const pdfInput = document.getElementById('pdf-input');
const viewer = document.getElementById('viewer');
const pdfContent = document.getElementById('pdf-content');
const selectionFrame = document.getElementById('selection-frame');
const emptyState = document.getElementById('empty-state');
const documentName = document.getElementById('document-name');
const selectionPreview = document.getElementById('selection-preview');
const previewPlaceholder = document.getElementById('preview-placeholder');
const decodeButton = document.getElementById('decode-button');
const copyImageButton = document.getElementById('copy-image-button');
const decodedText = document.getElementById('decoded-text');
const copyTextButton = document.getElementById('copy-text-button');
const status = document.getElementById('status');

const state = {
  document: null,
  pageImages: [],
  offset: { x: 16, y: 16 },
  drag: null,
  selectionBlob: null,
  previewUrl: null,
};

function setStatus(message, error = false) {
  status.textContent = message;
  status.classList.toggle('error', error);
}

function applyTransform() {
  pdfContent.style.transform = `translate(${state.offset.x}px, ${state.offset.y}px)`;
}

function clampOffset() {
  if (!state.document) {
    return;
  }
  const minX = 80 - pdfContent.offsetWidth;
  const maxX = viewer.clientWidth - 80;
  const minY = 80 - pdfContent.offsetHeight;
  const maxY = viewer.clientHeight - 80;
  state.offset.x = Math.max(minX, Math.min(maxX, state.offset.x));
  state.offset.y = Math.max(minY, Math.min(maxY, state.offset.y));
}

function resizeFrame() {
  const size = Math.max(120, Math.min(320, viewer.clientWidth * 0.6, viewer.clientHeight * 0.6));
  selectionFrame.style.width = `${size}px`;
  selectionFrame.style.height = `${size}px`;
  selectionFrame.style.left = `${(viewer.clientWidth - size) / 2}px`;
  selectionFrame.style.top = `${(viewer.clientHeight - size) / 2}px`;
}

function resetResult() {
  state.selectionBlob = null;
  decodedText.value = '';
  copyTextButton.disabled = true;
  copyImageButton.disabled = true;
  selectionPreview.hidden = true;
  previewPlaceholder.hidden = false;
  if (state.previewUrl) {
    URL.revokeObjectURL(state.previewUrl);
    state.previewUrl = null;
  }
}

async function loadPdf(file) {
  if (!file) {
    return;
  }
  resetResult();
  decodeButton.disabled = true;
  pdfInput.disabled = true;
  setStatus('Rendu du PDF en cours…');
  try {
    const response = await fetch(`/api/documents?name=${encodeURIComponent(file.name)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/pdf' },
      body: file,
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(payload.error || `Erreur HTTP ${response.status}`);
    }
    state.document = payload;
    state.pageImages = [];
    pdfContent.replaceChildren();
    const images = payload.pages.map((page) => {
      const image = new Image();
      image.className = 'page-image';
      image.src = page.url;
      image.alt = `Page ${page.number}`;
      image.draggable = false;
      pdfContent.append(image);
      state.pageImages.push(image);
      return image;
    });
    await Promise.all(images.map((image) => image.decode().catch(() => {})));
    pdfContent.style.width = `${Math.max(280, viewer.clientWidth - 32)}px`;
    state.offset = { x: 16, y: 16 };
    clampOffset();
    applyTransform();
    resizeFrame();
    emptyState.hidden = true;
    documentName.textContent = payload.name;
    decodeButton.disabled = false;
    setStatus(`${payload.pages.length} page(s) chargée(s). Placez un QR code sous le cadre.`);
  } catch (error) {
    setStatus(error.message, true);
  } finally {
    pdfInput.disabled = false;
  }
}

viewer.addEventListener('pointerdown', (event) => {
  if (!state.document || event.button !== 0) {
    return;
  }
  state.drag = {
    pointerId: event.pointerId,
    startX: event.clientX,
    startY: event.clientY,
    originX: state.offset.x,
    originY: state.offset.y,
  };
  viewer.setPointerCapture(event.pointerId);
  viewer.classList.add('dragging');
});

viewer.addEventListener('pointermove', (event) => {
  if (!state.drag || state.drag.pointerId !== event.pointerId) {
    return;
  }
  state.offset.x = state.drag.originX + event.clientX - state.drag.startX;
  state.offset.y = state.drag.originY + event.clientY - state.drag.startY;
  clampOffset();
  applyTransform();
});

function stopDragging(event) {
  if (!state.drag || state.drag.pointerId !== event.pointerId) {
    return;
  }
  if (viewer.hasPointerCapture(event.pointerId)) {
    viewer.releasePointerCapture(event.pointerId);
  }
  state.drag = null;
  viewer.classList.remove('dragging');
}

viewer.addEventListener('pointerup', stopDragging);
viewer.addEventListener('pointercancel', stopDragging);

viewer.addEventListener('wheel', (event) => {
  if (!state.document) {
    return;
  }
  event.preventDefault();
  state.offset.y -= event.deltaY;
  clampOffset();
  applyTransform();
}, { passive: false });

function captureSelection() {
  if (!state.document) {
    return null;
  }
  const frameRect = selectionFrame.getBoundingClientRect();
  const scale = 2;
  const canvas = document.createElement('canvas');
  canvas.width = Math.max(1, Math.round(frameRect.width * scale));
  canvas.height = Math.max(1, Math.round(frameRect.height * scale));
  const context = canvas.getContext('2d');
  context.fillStyle = '#ffffff';
  context.fillRect(0, 0, canvas.width, canvas.height);
  let captured = false;
  for (const image of state.pageImages) {
    const imageRect = image.getBoundingClientRect();
    if (!image.complete || !image.naturalWidth || !imageRect.width) {
      continue;
    }
    const left = Math.max(imageRect.left, frameRect.left);
    const top = Math.max(imageRect.top, frameRect.top);
    const right = Math.min(imageRect.right, frameRect.right);
    const bottom = Math.min(imageRect.bottom, frameRect.bottom);
    if (right <= left || bottom <= top) {
      continue;
    }
    const sourceX = (left - imageRect.left) / imageRect.width * image.naturalWidth;
    const sourceY = (top - imageRect.top) / imageRect.height * image.naturalHeight;
    const sourceWidth = (right - left) / imageRect.width * image.naturalWidth;
    const sourceHeight = (bottom - top) / imageRect.height * image.naturalHeight;
    context.drawImage(
      image,
      sourceX,
      sourceY,
      sourceWidth,
      sourceHeight,
      (left - frameRect.left) * scale,
      (top - frameRect.top) * scale,
      (right - left) * scale,
      (bottom - top) * scale,
    );
    captured = true;
  }
  return captured ? canvas : null;
}

function canvasToBlob(canvas) {
  return new Promise((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (blob) {
        resolve(blob);
      } else {
        reject(new Error('Impossible de créer l’image de la sélection.'));
      }
    }, 'image/png');
  });
}

function setPreview(blob) {
  if (state.previewUrl) {
    URL.revokeObjectURL(state.previewUrl);
  }
  state.selectionBlob = blob;
  state.previewUrl = URL.createObjectURL(blob);
  selectionPreview.src = state.previewUrl;
  selectionPreview.hidden = false;
  previewPlaceholder.hidden = true;
  copyImageButton.disabled = false;
}

async function decodeBlob(blob) {
  setPreview(blob);
  setStatus('Décodage en cours…');
  try {
    const response = await fetch('/api/decode', {
      method: 'POST',
      headers: { 'Content-Type': 'image/png' },
      body: blob,
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(payload.error || `Erreur HTTP ${response.status}`);
    }
    const texts = (payload.results || []).map((result) => result.text).filter(Boolean);
    decodedText.value = texts.join('\n\n');
    copyTextButton.disabled = texts.length === 0;
    if (texts.length === 1) {
      setStatus('QR code décodé.');
    } else if (texts.length > 1) {
      setStatus(`${texts.length} QR codes décodés.`);
    } else {
      setStatus('Aucun QR code détecté. Ajustez la zone.', true);
    }
  } catch (error) {
    decodedText.value = '';
    copyTextButton.disabled = true;
    setStatus(error.message, true);
  }
}

async function decodeSelection() {
  const canvas = captureSelection();
  if (!canvas) {
    setStatus('Placez une page PDF sous le cadre avant de décoder.', true);
    return;
  }
  decodeButton.disabled = true;
  try {
    const blob = await canvasToBlob(canvas);
    await decodeBlob(blob);
  } catch (error) {
    setStatus(error.message, true);
  } finally {
    decodeButton.disabled = !state.document;
  }
}

function loadImage(blob) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(blob);
    const image = new Image();
    image.onload = () => {
      URL.revokeObjectURL(url);
      resolve(image);
    };
    image.onerror = () => {
      URL.revokeObjectURL(url);
      reject(new Error('L’image collée est illisible.'));
    };
    image.src = url;
  });
}

document.addEventListener('paste', async (event) => {
  const items = Array.from(event.clipboardData?.items || []);
  const item = items.find((entry) => entry.type.startsWith('image/'));
  if (!item) {
    return;
  }
  event.preventDefault();
  const blob = item.getAsFile();
  if (!blob) {
    return;
  }
  try {
    const image = await loadImage(blob);
    const canvas = document.createElement('canvas');
    canvas.width = 640;
    canvas.height = 640;
    const context = canvas.getContext('2d');
    context.fillStyle = '#ffffff';
    context.fillRect(0, 0, canvas.width, canvas.height);
    const scale = Math.min(canvas.width / image.naturalWidth, canvas.height / image.naturalHeight);
    const width = image.naturalWidth * scale;
    const height = image.naturalHeight * scale;
    context.drawImage(image, (canvas.width - width) / 2, (canvas.height - height) / 2, width, height);
    const png = await canvasToBlob(canvas);
    await decodeBlob(png);
  } catch (error) {
    setStatus(error.message, true);
  }
});

copyImageButton.addEventListener('click', async () => {
  if (!state.selectionBlob) {
    return;
  }
  try {
    if (!navigator.clipboard || !window.ClipboardItem) {
      throw new Error('La copie d’image n’est pas disponible dans ce navigateur.');
    }
    await navigator.clipboard.write([
      new ClipboardItem({ 'image/png': state.selectionBlob }),
    ]);
    setStatus('Image de la sélection copiée.');
  } catch (error) {
    setStatus(error.message, true);
  }
});

copyTextButton.addEventListener('click', async () => {
  if (!decodedText.value) {
    return;
  }
  try {
    await navigator.clipboard.writeText(decodedText.value);
    setStatus('Texte décodé copié.');
  } catch (error) {
    setStatus(error.message, true);
  }
});

pdfInput.addEventListener('change', () => {
  loadPdf(pdfInput.files[0]);
});

decodeButton.addEventListener('click', decodeSelection);

window.addEventListener('resize', () => {
  if (state.document) {
    pdfContent.style.width = `${Math.max(280, viewer.clientWidth - 32)}px`;
    clampOffset();
    applyTransform();
  }
  resizeFrame();
});

resizeFrame();

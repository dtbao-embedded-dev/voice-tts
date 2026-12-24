/* Voice TTS - pure text helpers: what a file or a paste turns into before it
   is read. No DOM here, so `node test_web.js` checks it as the page runs it. */

'use strict';

(function (root) {
  // A pause written in the text, [nghỉ 0.8s]: the same pattern as _PAUSE in app.py,
  // which turns it into silence. Here it only has to stay in one piece.
  const PAUSE = '\\[\\s{0,4}(?:' + ['nghỉ', 'nghi', 'pause', 'break'].flatMap((w) => [w, w.normalize('NFD')]).join('|')
    + ')\\s{0,4}[:=]?\\s{0,4}(?:(?:\\d{1,6}(?:[.,]\\d{1,6})?|[.,]\\d{1,6})\\s{0,4}(?:ms|gi(?:â|a\u0302)y|s)?)?\\s{0,4}\\]';
  const PAUSE_AT = new RegExp(PAUSE, 'iuy');
  const PAUSES = new RegExp(PAUSE, 'giu');

  // The end of the pause tag that starts at `i`, or 0 if none does.
  function pauseEnd(src, i) {
    PAUSE_AT.lastIndex = i;
    return PAUSE_AT.test(src) ? PAUSE_AT.lastIndex : 0;
  }

  // Markdown is written to be looked at; read aloud, its syntax is noise. Keep
  // the words and drop the marks: code blocks go entirely (nobody wants C read
  // to them), link text stays and its URL goes, table cells become a list.
  function stripMarkdown(src) {
    const lines = src.replace(/\r\n?/g, '\n').split('\n');
    const out = [];
    let fence = null;   // the ``` or ~~~ that opened the block being skipped

    for (let line of lines) {
      const opener = line.match(/^\s{0,3}(`{3,}|~{3,})/);
      if (fence) {
        if (opener && opener[1][0] === fence[0] && opener[1].length >= fence.length) fence = null;
        continue;
      }
      if (opener) { fence = opener[1]; continue; }

      if (/^\s{0,3}\[[^\]]+\]:\s*\S/.test(line) && !pauseEnd(line, line.indexOf('['))) continue;          // [ref]: url
      if (/^\s{0,3}([-*_])(\s*\1){2,}\s*$/.test(line)) continue;      // --- *** ___
      if (/^\s{0,3}=+\s*$/.test(line)) continue;                      // setext ===
      if (/^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(line)) continue;  // |---|

      line = line.replace(/^\s{0,3}#{1,6}\s+(.*?)(\s+#+)?\s*$/, '$1');  // # heading #
      line = line.replace(/^(\s*>\s?)+/, '');                          // > quote
      line = line.replace(/^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?/, '');  // - [x] item
      if (/^\s*\|.*\|\s*$/.test(line)) {                               // | a | b |
        line = line.trim().replace(/^\||\|$/g, '').split('|').map((c) => c.trim()).join(', ');
      }
      out.push(line);
    }

    let text = out.join('\n');
    // Escaped marks are kept as the characters they protect; park them first so
    // the emphasis rules below never see them.
    const escaped = [];
    text = text.replace(PAUSES, (tag) => {
      escaped.push(tag);
      return `\u0000${escaped.length - 1}\u0000`;
    });
    text = text.replace(/\\([\\`*_{}[\]()#+\-.!~|<>])/g, (_, c) => {
      escaped.push(c);
      return `\u0000${escaped.length - 1}\u0000`;
    });
    text = text
      .replace(/!\[[^\]]*\]\([^)]*\)/g, '')                     // images
      .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')                  // [text](url)
      .replace(/\[([^\]]+)\]\[[^\]]*\]/g, '$1')                 // [text][ref]
      .replace(/<(?:https?|mailto|ftp):[^>\s]*>/gi, '')         // <https://...>
      .replace(/<br\s*\/?>/gi, '\n')
      .replace(/<(?!\/?en>)\/?[a-z][^>]*>/gi, '')               // HTML, but not <en>
      .replace(/`([^`]+)`/g, '$1')                              // `code`
      .replace(/(\*\*|__)(?=\S)([\s\S]*?\S)\1/g, '$2')           // **bold** __bold__
      .replace(/(^|[^\w*])\*(?=\S)([^*\n]*?\S)\*(?![\w*])/g, '$1$2')   // *italic*
      .replace(/(^|[^\w])_(?=\S)([^_\n]*?\S)_(?!\w)/g, '$1$2')         // _italic_
      .replace(/~~(?=\S)([\s\S]*?\S)~~/g, '$1');                // ~~strike~~
    text = text.replace(/\u0000(\d+)\u0000/g, (_, i) => escaped[Number(i)]);

    return text
      .split('\n').map((l) => l.replace(/[ \t]+/g, ' ').replace(/ +$/, '')).join('\n')
      .replace(/ +([.,;:!?])/g, '$1')    // "Ảnh  ở đây" left by a dropped image
      .replace(/\n{3,}/g, '\n\n')
      .trim();
  }

  // A dropped or picked file, as text to read. UTF-8, with or without a BOM;
  // Markdown is recognised by its extension only, so a .txt stays as written.
  // Anything else - another extension, bytes that are not UTF-8 - throws, so a
  // stray image never replaces what the user typed.
  function decodeFile(bytes, name) {
    if (!/\.(txt|md|markdown)$/i.test(name)) throw new Error('Chỉ mở được file .txt hoặc .md');
    let text;
    try {
      text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
    } catch {
      throw new Error(`${name} không phải văn bản UTF-8`);
    }
    text = text.replace(/\r\n?/g, '\n');
    return /\.(md|markdown)$/i.test(name) ? stripMarkdown(text) : text;
  }

  const ENDS = '.!?…';
  const CLOSERS = '"\'”’)]}»';
  // Words that end in a dot without ending the sentence (lower case, dots kept).
  const ABBREVIATIONS = new Set(['v.v', 'tp', 'ts', 'ths', 'pgs', 'gs', 'bs', 'ks', 'tr',
    'mr', 'mrs', 'ms', 'dr', 'st', 'e.g', 'i.e', 'vs', 'no', 'fig']);

  // The sentences of `src`, each `{start, end, text}` with `text` exactly
  // `src.slice(start, end)`, so the page can highlight the one being read.
  // A sentence ends at . ! ? … (plus closing quotes or brackets) before a space,
  // or at a line break. Nothing inside <en>...</en> splits: the backend reads
  // that span as one English piece. A pause tag belongs to the sentence after it.
  // A piece with no letter or digit (a rule,
  // a lone "...") rides with the sentence before it; at the start it is dropped.
  function splitSentences(src) {
    const out = [];
    const push = (from, to) => {
      while (from < to && /\s/.test(src[from])) from++;
      while (to > from && /\s/.test(src[to - 1])) to--;
      if (from >= to) return;
      const piece = src.slice(from, to);
      const words = piece.replace(PAUSES, '');
      if (!/[\p{L}\p{N}]/u.test(words)) {
        const last = out[out.length - 1];
        if (last) { last.end = to; last.text = src.slice(last.start, to); return; }
        if (words === piece) return;   // no pause in it either: nothing to read
      }
      out.push({ start: from, end: to, text: src.slice(from, to) });
    };

    let start = 0, inEn = false;
    for (let i = 0; i < src.length; i++) {
      const c = src[i];
      if (c === '<') {
        const tag = src.slice(i, i + 5).toLowerCase();
        if (tag.startsWith('<en>')) inEn = true;
        else if (tag === '</en>') inEn = false;
        continue;
      }
      if (inEn) continue;
      if (c === '[') { i = Math.max(i, pauseEnd(src, i) - 1); continue; }
      if (c === '\n') { push(start, i); start = i + 1; continue; }
      if (!ENDS.includes(c)) continue;

      let j = i;
      while (j < src.length && ENDS.includes(src[j])) j++;
      const lone = j - i === 1 && c === '.';
      while (j < src.length && CLOSERS.includes(src[j])) j++;
      // 3.14, example.com, ESP32.bin: no space after it, no sentence end.
      if (j < src.length && !/\s/.test(src[j]) && !pauseEnd(src, j)) { i = j - 1; continue; }
      if (lone) {
        const word = (src.slice(start, i).match(/[\p{L}.]+$/u) || [''])[0].toLowerCase();
        if (ABBREVIATIONS.has(word)) { i = j - 1; continue; }
      }
      push(start, j);
      start = j;
      i = j - 1;
    }
    push(start, src.length);
    return out;
  }

  // The silence between two sentences, in seconds, given the text between them.
  // The engine's own figures for one reading (V3_GAP_SILENCE in vieneu); like
  // the speech, they shrink as the speed goes up.
  function pauseSeconds(between, speed) {
    return (between.includes('\n') ? 0.7 : 0.5) / speed;
  }

  // How many samples of 16-bit `pcm` are quiet before its first sound and after
  // its last one. Quiet is what the engine calls so: a 10 ms window averaging
  // under -45 dB. All quiet: both are the whole length.
  function quietEdges(pcm, rate) {
    const QUIET = 32767 * 10 ** (-45 / 20);
    const size = Math.max(1, Math.round(rate / 100));
    const loud = (from, to) => {
      let sum = 0;
      for (let i = from; i < to; i++) sum += Math.abs(pcm[i]);
      return sum > QUIET * (to - from);
    };
    let lead = 0, tail = 0;
    while (lead < pcm.length && !loud(lead, Math.min(lead + size, pcm.length))) lead += size;
    if (lead >= pcm.length) return { lead: pcm.length, tail: pcm.length };
    while (!loud(Math.max(0, pcm.length - tail - size), pcm.length - tail)) tail += size;
    return { lead, tail };
  }

  // What to tell the user when getUserMedia fails, by the error's name. The
  // names are the browser's own; DevicesNotFoundError and TrackStartError are
  // older Chromium spellings of NotFoundError and NotReadableError.
  const MIC_PROBLEMS = {
    none: 'Không tìm thấy micro nào trên máy này - cắm micro (qua Remote Desktop thì bật chuyển tiếp micro), hoặc chọn file ghi sẵn.',
    denied: 'Chưa được phép dùng micro - cho phép trong hộp thoại, hoặc Cài đặt Windows › Quyền riêng tư › Micro.',
    busy: 'Micro đang bị app khác giữ hoặc driver lỗi - đóng app đang dùng micro rồi thử lại.',
  };
  const MIC_CAUSES = {
    NotFoundError: 'none', DevicesNotFoundError: 'none', OverconstrainedError: 'none',
    NotAllowedError: 'denied', SecurityError: 'denied',
    NotReadableError: 'busy', TrackStartError: 'busy', AbortError: 'busy',
  };

  function micProblem(name) {
    const cause = MIC_CAUSES[name];
    return cause ? MIC_PROBLEMS[cause] : `Không mở được micro (${name || 'lỗi không rõ'}).`;
  }

  const api = { stripMarkdown, decodeFile, splitSentences, pauseSeconds, quietEdges,
    micProblem };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.VoiceText = api;
})(this);

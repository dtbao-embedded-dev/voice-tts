// Fast checks for the page's pure text helpers (web/text.js), under node:
//
//     node test_web.js
//
// No browser and no backend: what is tested here is what decides which words
// reach the engine, so it is checked byte for byte.

'use strict';

const assert = require('node:assert/strict');
const text = require('./web/text.js');

function checkStripMarkdown() {
  const { stripMarkdown } = text;
  const cases = [
    ['# Tiêu đề\n\nĐoạn văn.', 'Tiêu đề\n\nĐoạn văn.'],
    ['## Mục 2 ##', 'Mục 2'],
    ['Tiêu đề\n=======\n\nThân bài', 'Tiêu đề\n\nThân bài'],
    ['Một **đậm** và *nghiêng*, __đậm__ và _nghiêng_, ~~gạch~~.',
      'Một đậm và nghiêng, đậm và nghiêng, gạch.'],
    // snake_case and a lone asterisk are words, not emphasis.
    ['Gọi read_config_file với 2 * 3', 'Gọi read_config_file với 2 * 3'],
    ['Xem [tài liệu](https://example.com/docs "tựa") và [ref][1].\n\n[1]: https://x.y',
      'Xem tài liệu và ref.'],
    ['Ảnh ![sơ đồ khối](img/block.png) ở đây.', 'Ảnh ở đây.'],
    ['Link <https://example.com> tự động.', 'Link tự động.'],
    ['- một\n* hai\n+ ba\n1. bốn\n2) năm\n- [ ] việc\n- [x] xong',
      'một\nhai\nba\nbốn\nnăm\nviệc\nxong'],
    ['> Trích dẫn\n> > lồng nhau', 'Trích dẫn\nlồng nhau'],
    ['| Chân | Chức năng |\n|---|:---:|\n| GPIO0 | Boot |\n| EN | Reset |',
      'Chân, Chức năng\nGPIO0, Boot\nEN, Reset'],
    ['Trước\n\n```c\nint main(void) { return 0; }\n```\n\nSau', 'Trước\n\nSau'],
    ['Trước\n~~~\ncode\n~~~\nSau', 'Trước\nSau'],
    ['Gọi `esp_restart()` để khởi động lại.', 'Gọi esp_restart() để khởi động lại.'],
    ['Phần một\n\n---\n\nPhần hai\n\n***', 'Phần một\n\nPhần hai'],
    ['Dòng<br>mới và <b>đậm</b>, giữ <en>board</en>.', 'Dòng\nmới và đậm, giữ <en>board</en>.'],
    ['Giá \\*không\\* nghiêng', 'Giá *không* nghiêng'],
    ['a\n\n\n\n\nb   ', 'a\n\nb'],
    // A pause tag is kept, even where it looks like a link or a reference.
    ['Một [nghỉ 0.8s](x) hai [nghỉ][pause 1s] ba.\n[nghỉ 1s]: bốn',
      'Một [nghỉ 0.8s](x) hai [nghỉ][pause 1s] ba.\n[nghỉ 1s]: bốn'],
  ];
  for (const [src, want] of cases) {
    assert.equal(stripMarkdown(src), want, JSON.stringify(src));
  }
  console.log('markdown: headings, emphasis, links, images, lists, quotes, tables, code');
}

function checkDecode() {
  const { decodeFile } = text;
  const bytes = (s) => new TextEncoder().encode(s);
  const bom = new Uint8Array([0xef, 0xbb, 0xbf, ...bytes('Xin chào')]);
  assert.equal(decodeFile(bom, 'a.txt'), 'Xin chào', 'BOM kept');
  assert.equal(decodeFile(bytes('# Đầu\r\nthân'), 'GHI-CHU.MD'), 'Đầu\nthân', '.md not stripped');
  assert.equal(decodeFile(bytes('# giữ nguyên\r\n'), 'a.txt'), '# giữ nguyên\n', '.txt changed');
  assert.equal(decodeFile(bytes('*x*'), 'a.markdown'), 'x', '.markdown not stripped');
  // Anything else is refused before it can replace what the user typed.
  assert.throws(() => decodeFile(bytes('x'), 'anh.png'), /txt|md/, 'a .png accepted');
  assert.throws(() => decodeFile(new Uint8Array([0x89, 0x50, 0xff, 0xfe]), 'a.txt'),
    /UTF-8/, 'binary bytes decoded');
  console.log('decode: UTF-8 with or without BOM, CRLF, Markdown by extension only');
}

function checkSplit() {
  const { splitSentences } = text;
  const texts = (src) => splitSentences(src).map((s) => s.text);
  const cases = [
    ['Xin chào. Tôi là Nas! Bạn khỏe không?', ['Xin chào.', 'Tôi là Nas!', 'Bạn khỏe không?']],
    // Decimals, abbreviations and domains are not sentence ends.
    ['Giá 3.14 đô, v.v. và nhiều thứ. Xem docs.espressif.com nhé.',
      ['Giá 3.14 đô, v.v. và nhiều thứ.', 'Xem docs.espressif.com nhé.']],
    ['TP. Hồ Chí Minh và PGS. TS. An đến. Hết', ['TP. Hồ Chí Minh và PGS. TS. An đến.', 'Hết']],
    ['Dòng một\nDòng hai\n\n  Dòng ba  ', ['Dòng một', 'Dòng hai', 'Dòng ba']],
    ['Chờ đã... Rồi sao?! Thôi…', ['Chờ đã...', 'Rồi sao?!', 'Thôi…']],
    ['"Xin chào." Anh ấy nói. (Thật vậy.) Xong', ['"Xin chào."', 'Anh ấy nói.', '(Thật vậy.)', 'Xong']],
    // Nothing to say on its own: it rides with the sentence before.
    ['Một.\n---\nHai. 123.', ['Một.\n---', 'Hai.', '123.']],
    ['...\nMở đầu.', ['Mở đầu.']],
    // What the user marked as English is read as one piece.
    ['Nói <en>Hello. How are you?</en> rồi đi. Hết.', ['Nói <en>Hello. How are you?</en> rồi đi.', 'Hết.']],
    ['  \n \t ', []],
    // A pause tag starts the sentence after it; alone on a line it ends the one before.
    ['Một. [nghỉ 0.8s] Hai. Ba', ['Một.', '[nghỉ 0.8s] Hai.', 'Ba']],
    ['Một.[nghỉ .8s]Hai', ['Một.', '[nghỉ .8s]Hai']],
    ['Một\n[pause: 2s]\nHai', ['Một\n[pause: 2s]', 'Hai']],
    ['[nghỉ 1s]\nMột', ['[nghỉ 1s]', 'Một']],
    ['Chờ [nghi 0,5 giây] rồi đi. Xem.[1] nhé', ['Chờ [nghi 0,5 giây] rồi đi.', 'Xem.[1] nhé']],
  ];
  for (const [src, want] of cases) {
    assert.deepEqual(texts(src), want, JSON.stringify(src));
    for (const s of splitSentences(src)) {
      assert.equal(src.slice(s.start, s.end), s.text, `offsets of ${JSON.stringify(s.text)}`);
    }
  }
  console.log('sentences: ends, abbreviations, decimals, line breaks, <en> spans, offsets');
}

function checkMicProblem() {
  const { micProblem } = text;
  // Each getUserMedia failure names its own cause: a machine with no microphone
  // at all (a Remote Desktop session without mic redirection) is not "held by
  // another app".
  const cases = [
    ['NotFoundError', /Không tìm thấy micro/],
    ['DevicesNotFoundError', /Không tìm thấy micro/],
    ['OverconstrainedError', /Không tìm thấy micro/],
    ['NotAllowedError', /Chưa được phép/],
    ['SecurityError', /Chưa được phép/],
    ['NotReadableError', /app khác/],
    ['AbortError', /app khác/],
    ['TypeError', /Không mở được micro \(TypeError\)/],
    ['', /Không mở được micro \(lỗi không rõ\)/],
  ];
  for (const [name, want] of cases) assert.match(micProblem(name), want, name);
  for (const name of ['NotFoundError', 'NotAllowedError', 'TypeError']) {
    assert.doesNotMatch(micProblem(name), /app khác/, `${name} blamed on another app`);
  }
  console.log('mic: no device, no permission, busy and anything else say so apart');
}

function checkPauses() {
  const { quietEdges, pauseSeconds } = text;
  const rate = 1000;   // a window is then 10 samples
  const pcm = (...runs) => Int16Array.from(runs.flatMap(([n, v]) => Array(n).fill(v)));
  assert.deepEqual(quietEdges(pcm([100, 0], [50, 5000], [200, 20]), rate), { lead: 100, tail: 200 });
  assert.deepEqual(quietEdges(pcm([50, -5000]), rate), { lead: 0, tail: 0 }, 'negative is sound too');
  assert.deepEqual(quietEdges(pcm([57, 3]), rate), { lead: 57, tail: 57 }, 'all quiet');
  assert.deepEqual(quietEdges(pcm([4, 9000]), rate), { lead: 0, tail: 0 }, 'under one window');
  assert.deepEqual(quietEdges(new Int16Array(0), rate), { lead: 0, tail: 0 });

  assert.equal(pauseSeconds(' ', 1), 0.5);
  assert.equal(pauseSeconds('\n', 1), 0.7);
  assert.equal(pauseSeconds('\n\n  ', 2), 0.35);
  assert.equal(pauseSeconds('', 0.5), 1);
  console.log('pauses: the quiet ends of a sentence, 0.5 s between two, 0.7 s at a line break');
}

checkPauses();
checkStripMarkdown();
checkDecode();
checkSplit();
checkMicProblem();
console.log('OK');

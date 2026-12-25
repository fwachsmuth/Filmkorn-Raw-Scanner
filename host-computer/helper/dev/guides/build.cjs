const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const { PDFDocument, PDFName, PDFString } = require('pdf-lib');
const { marked } = require('marked');
const { chromium } = require('playwright-core');

const wiki = path.resolve(__dirname, '../../../../../Filmkorn-Raw-Scanner.wiki');
const output = path.resolve(__dirname, '../../tools/guides');
const base = 'https://github.com/fwachsmuth/Filmkorn-Raw-Scanner/wiki/';
const style = fs.readFileSync(path.join(__dirname, 'print.css'), 'utf8');
const git = (...args) => execFileSync('git', ['-C', wiki, ...args], { maxBuffer: 16 * 1024 * 1024 });
const ref = process.argv[2];
if (!ref) throw new Error('Specify a wiki branch or commit, e.g. npm run build -- guides-1.3');
const commit = git('rev-parse', '--verify', '--end-of-options', ref + '^{commit}').toString().trim();
const read = file => git('show', commit + ':' + file);

function guide(lang, page, title) {
  const source = read(page + '.md').toString();
  const match = source.match(/^\*Scanner(?: firmware|-Firmware) (\d+\.\d+\.\d+)\*$/m);
  if (!match) throw new Error('Missing firmware version in ' + page);
  const version = match[1];
  const name = 'Filmkorn Scanner ' + version + ' - ' + title;
  const body = marked.parse(source.replace(match[0], ''));
  const html = `<!doctype html><html lang="${lang}"><meta charset="utf-8">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self'; style-src 'unsafe-inline'">
    <title>${name}</title><style>:root{--name:"${name}"} ${style}</style>
    <body><header><b>Filmkorn Scanner</b><span>Firmware ${version}</span></header>
    <h1>${title}</h1><main>${body}</main></body></html>`;
  return { page, version, name, html };
}

function pageNumbers(doc) {
  const pages = doc.getPages().map(p => p.ref);
  const numbers = {};
  for (const [key, dest] of doc.catalog.lookup(PDFName.of('Dests')).entries()) {
    numbers[key.decodeText()] = pages.indexOf(dest.get(0)) + 1;
  }
  return numbers;
}

async function print(browser, { page, html }, other) {
  const tab = await browser.newPage({ offline: true });
  await tab.route('**/*', route => {
    const url = route.request().url();
    if (url === base + page) return route.fulfill({ contentType: 'text/html', body: html });
    if (url.startsWith(base + 'images/')) {
      const file = decodeURIComponent(url.slice(base.length));
      return route.fulfill({ contentType: 'image/png', body: read(file) });
    }
    return route.abort();
  });
  await tab.goto(base + page);
  await tab.evaluate(async () => {
    await Promise.all([...document.images].map(img => img.decode()));
    for (const h of document.querySelectorAll('h2,h3')) {
      h.id = h.textContent.toLowerCase().replace(/[^\p{L}\p{N}_ -]/gu, '').replaceAll(' ', '-');
    }
    for (const a of document.querySelectorAll('a[href^="#"]')) {
      if (!document.getElementById(decodeURIComponent(a.hash.slice(1)))) throw new Error(a.href);
    }
    let section;
    for (const element of [...document.querySelector('main').children]) {
      if (element.matches('h2, #pairing, #pairing--kopplung')) {
        section = document.createElement('section');
        element.before(section);
      }
      if (section) section.append(element);
    }
    await document.fonts.ready;
  });
  // Use the actual print destinations, including headings that share a page.
  const options = { preferCSSPageSize: true, printBackground: true, tagged: true, outline: true };
  const numbers = pageNumbers(await PDFDocument.load(await tab.pdf(options)));
  await tab.evaluate(numbers => {
    for (const link of document.querySelectorAll('main > ul:first-of-type a')) {
      const n = numbers[link.hash.slice(1)];
      if (!n) throw new Error('No printed page for ' + link.hash);
      link.dataset.page = n;
    }
  }, numbers);
  const pdf = await PDFDocument.load(await tab.pdf(options));
  await tab.close();
  const final = pageNumbers(pdf);
  if (Object.keys(numbers).some(id => numbers[id] !== final[id])) {
    throw new Error('Adding page numbers changed the layout of ' + page);
  }
  // The other language travels with this PDF, even on a drive without Internet access.
  const first = pdf.getPage(0);
  for (const ref of first.node.Annots().asArray()) {
    const link = pdf.context.lookup(ref);
    const url = link.lookup(PDFName.of('A'))?.lookup(PDFName.of('URI'));
    if (url?.decodeText() === base + other.page) {
      link.set(PDFName.of('A'), pdf.context.obj({
        S: 'GoToR', F: PDFString.of(other.name + '.pdf'), D: [0, 'Fit'],
      }));
    }
  }
  pdf.setSubject('Filmkorn Raw Scanner wiki ' + commit);
  return pdf.save();
}

async function build() {
  const guides = [
    guide('en', '3.-User-Guide-EN', 'User Guide'),
    guide('de', '3.-Bedienungsanleitung', 'Bedienungsanleitung'),
  ];
  if (guides[0].version !== guides[1].version) throw new Error('The guide versions differ');
  const browser = await chromium.launch({ channel: 'chrome', chromiumSandbox: true });
  try {
    for (const [i, g] of guides.entries()) g.pdf = await print(browser, g, guides[1 - i]);
    fs.mkdirSync(output, { recursive: true });
    for (const g of guides) {
      const file = path.join(output, g.name + '.pdf');
      fs.writeFileSync(file, g.pdf);
      console.log(file);
    }
  } finally {
    await browser.close();
  }
}

build().catch(error => {
  console.error(error);
  process.exitCode = 1;
});

// 从标准输入读取已校验的 Word 97–2003 原件，以纯文档解析器提取文字。
// 支持 --batch 模式：通过 stdin 传入 [{key, path}]，单进程复用解析器批量返回结果。
const { readFileSync } = require("node:fs");
const WordExtractor = require("word-extractor");

async function extractBuffer(extractor, buffer) {
  const document = await extractor.extract(buffer);
  const paragraphs = [document.getBody(), document.getFootnotes(), document.getEndnotes()];
  return paragraphs.filter(item => item.trim()).join("\n\n");
}

async function main() {
  const extractor = new WordExtractor();
  if (process.argv.includes("--batch")) {
    const items = JSON.parse(readFileSync(0, "utf8"));
    const results = {};
    for (const item of items) {
      try {
        results[item.key] = { ok: true, text: await extractBuffer(extractor, readFileSync(item.path)) };
      } catch (error) {
        results[item.key] = { ok: false, error: String(error?.message || error).slice(0, 300) };
      }
    }
    process.stdout.write(JSON.stringify(results));
    return;
  }
  process.stdout.write(await extractBuffer(extractor, readFileSync(0)));
}

main().catch(error => {
  process.stderr.write(String(error?.message || error));
  process.exitCode = 1;
});

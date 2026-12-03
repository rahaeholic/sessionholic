// 미리보기(preview.html)가 file://로 열려도 예제를 읽을 수 있게 examples/*.json과 extra.json을 preview-data.js 하나로 묶는다.
// 예제를 바꾸면 `node tests/agent_blocks/build-preview-data.cjs`로 다시 만든다(tests/test_agent_blocks.cjs가 어긋남을 잡는다).
const fs = require('node:fs');
const path = require('node:path');

function build() {
  const dir = path.join(__dirname, 'examples'), groups = {};
  for (const name of fs.readdirSync(dir).filter((item) => item.endsWith('.json')).sort())
    groups[name.replace(/\.json$/, '')] = JSON.parse(fs.readFileSync(path.join(dir, name), 'utf8'));
  Object.assign(groups, JSON.parse(fs.readFileSync(path.join(__dirname, 'extra.json'), 'utf8')));
  return `// 자동 생성: node tests/agent_blocks/build-preview-data.cjs (직접 고치지 않는다)\nwindow.AGENT_BLOCK_EXAMPLES = ${JSON.stringify(groups, null, 1)};\n`;
}
if (require.main === module) fs.writeFileSync(path.join(__dirname, 'preview-data.js'), build());
module.exports = { build };

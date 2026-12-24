/* 数据层功能测试：node test_static.js
   从 docs/index.html 提取数据层脚本，加载真实 data.json，断言与原 Python 后端一致的语义 */
const fs = require('fs');
const path = require('path');

const html = fs.readFileSync(path.join(__dirname, 'docs', 'index.html'), 'utf8');
const blocks = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]);
if (blocks.length !== 2) { console.error('FAIL: 应有2个script块，实际', blocks.length); process.exit(1); }

const dataLayerSrc = blocks[0];
const data = JSON.parse(fs.readFileSync(path.join(__dirname, 'docs', 'data.json'), 'utf8'));

// 在受控作用域内执行数据层脚本
const sandbox = new Function(dataLayerSrc + '\nreturn {DB, matchAny, applyFilters, applyKeyword, buildOverview, buildDashboard, buildComments, buildFilters, buildCSV, csvQuote};');
const L = sandbox();
L.DB.generated_at = data.generated_at;
L.DB.comments = data.comments;
L.DB.summaries = data.summaries;

let pass = 0, fail = 0;
function eq(name, actual, expected) {
  if (actual === expected) { pass++; }
  else { fail++; console.error(`FAIL ${name}: actual=${JSON.stringify(actual)} expected=${JSON.stringify(expected)}`); }
}
function ok(name, cond) { if (cond) pass++; else { fail++; console.error('FAIL ' + name); } }

// ---- buildOverview ----
const ov = L.buildOverview();
eq('overview.repos', ov.totals.repos, data.summaries.length);
eq('overview.comments', ov.totals.comments, data.comments.length);
eq('overview.md_files', ov.totals.md_files, data.summaries.reduce((s, x) => s + x.md_file_count, 0));
eq('overview.prs', ov.totals.prs, data.summaries.reduce((s, x) => s + x.pr_count, 0));
eq('overview.unknown', ov.totals.unknown, data.comments.length - ov.totals.resolved - ov.totals.unresolved);
eq('overview.generated_at', ov.generated_at, data.generated_at);

// ---- buildDashboard（无筛选） ----
const db = L.buildDashboard({});
eq('dash.total', db.totals.comments, data.comments.length);
const resolved = data.comments.filter(c => c.comment_resolved === '已解决').length;
eq('dash.resolved', db.totals.resolved, resolved);
const byRepoSum = db.by_repo.reduce((s, r) => s + r.comment_count, 0);
eq('dash.by_repo sum', byRepoSum, data.comments.length);
const byAuthorSum = db.by_author.reduce((s, a) => s + a.total, 0);
eq('dash.by_author sum', byAuthorSum, data.comments.length);
const byMonthSum = db.by_month.reduce((s, m) => s + m.count, 0);
eq('dash.by_month sum', byMonthSum, data.comments.length);
ok('dash.by_month sorted', db.by_month.every((m, i) => i === 0 || db.by_month[i - 1].month <= m.month));
ok('dash.by_doc sorted', db.by_doc.every((d, i) => i === 0 || db.by_doc[i - 1].comment_count >= d.comment_count));
// by_branch pr_count/repo_count 正确性：抽一个分支手工核对
const sampleBranch = db.by_branch[0];
{
  const cs = data.comments.filter(c => (c.pr_branch || '(未知分支)') === sampleBranch.branch);
  const prs = new Set(cs.map(c => c.repo_full_name + '\0' + c.pr_number));
  const repos = new Set(cs.map(c => c.repo_full_name));
  eq('dash.branch comment_count', sampleBranch.comment_count, cs.length);
  eq('dash.branch pr_count', sampleBranch.pr_count, prs.size);
  eq('dash.branch repo_count', sampleBranch.repo_count, repos.size);
}

// ---- 筛选：单仓库 ----
const someRepo = data.summaries[0].repo_full_name;
const db1 = L.buildDashboard({ repo: someRepo });
const expect1 = data.comments.filter(c => c.repo_full_name === someRepo).length;
eq('dash.filter repo', db1.totals.comments, expect1);

// ---- 筛选：多值 + 模糊（逗号分隔） ----
const twoRepos = data.summaries.slice(0, 2).map(s => s.repo_full_name).join(',');
const db2 = L.buildDashboard({ repo: twoRepos });
const expect2 = data.comments.filter(c => twoRepos.toLowerCase().split(',').some(k => k.trim() && c.repo_full_name.toLowerCase().includes(k.trim()))).length;
eq('dash.filter multi-repo', db2.totals.comments, expect2);

// ---- 筛选：resolved + 日期 ----
const db3 = L.buildDashboard({ resolved: '未解决', dateFrom: '2026-01-01' });
const expect3 = data.comments.filter(c => (c.comment_resolved || '').includes('未解决') && (c.comment_time || '') >= '2026-01-01').length;
eq('dash.filter resolved+date', db3.totals.comments, expect3);

// ---- buildComments：分页 + 关键词 ----
const c1 = L.buildComments({}, 1, 50);
eq('comments.total', c1.total, data.comments.length);
eq('comments.page1 len', c1.data.length, Math.min(50, data.comments.length));
const c2 = L.buildComments({}, 2, 50);
eq('comments.page2 offset', c2.data[0].pr_number, data.comments[50].pr_number);
ok('comments.page2 diff', c2.data[0].comment_time !== undefined);
const kw = L.buildComments({ keyword: 'the' }, 1, 50);
const expectKw = data.comments.filter(c => ['comment_content', 'pr_title', 'md_file_path', 'replies'].some(f => ((c[f] || '')).toLowerCase().includes('the'))).length;
eq('comments.keyword', kw.total, expectKw);

// ---- buildFilters：级联 ----
const f0 = L.buildFilters({});
eq('filters.repos', f0.repos.length, data.summaries.length);
const f1 = L.buildFilters({ repo: someRepo });
const expectAuthors = [...new Set(data.comments.filter(c => c.repo_full_name === someRepo).map(c => c.comment_author).filter(Boolean))].sort();
eq('filters cascade authors', JSON.stringify(f1.authors), JSON.stringify(expectAuthors));
ok('filters.files no paren', f0.files.every(x => !x.startsWith('(')));

// ---- matchAny 语义 ----
ok('matchAny case-insensitive', L.matchAny('BoostKit/XXX', 'boostkit'));
ok('matchAny multi', L.matchAny('aaa', 'aaa,bbb'));
ok('matchAny no-match', !L.matchAny('aaa', 'zzz'));
ok('matchAny empty field', !L.matchAny('', 'zzz'));

// ---- CSV ----
const csv = L.buildCSV([['a"b', 'c\nd']], ['h1', 'h2']);
ok('csv quote+newline', csv.includes('"a""b') && csv.includes('"c\nd"') && csv.charCodeAt(0) === 0xFEFF);

console.log(`\n结果: ${pass} 通过, ${fail} 失败`);
process.exit(fail ? 1 : 0);

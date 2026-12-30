// Exercise the actual inline filename and note renderers with no network or storage.
const {test}=require("node:test");
const assert=require("node:assert/strict");
const {readFileSync}=require("node:fs");
const {resolve}=require("node:path");
const html=readFileSync(resolve(__dirname,"../../demo/pdf-tools.html"),"utf8");
function section(first,last){
  const start=html.indexOf(first),end=html.indexOf(last,start);
  assert.ok(start>=0&&end>start,first);
  return html.slice(start,end);
}
function mount(zh=false){
  const opened=[];
  const render=new Function("zh","el","previewJob",[
    '"use strict";const t=(cn,en)=>zh?cn:en;',
    section("const colors=",'$("brand").append'),
    section("function archiveName(","function uniquePath("),
    section("const reviewKinds=","const reviewCodes="),
    section("const notePage=","function safeReview("),
    section("const noteMessages=","async function previewJob("),
    section("function outputNotes(","function pump("),
    "return {tools,archiveName,outputNotes,displayNote,reviewNote}"
  ].join("\n"));
  return {...render(zh,(tag,cls,textContent)=>({tag,cls,textContent}),(...args)=>opened.push(args)),opened};
}
test("archive labels use the local clock, output count and a bounded safe tool label",()=>{
  const en=mount(),cn=mount(true),date=new Date(2026,0,7,9,4);
  assert.equal(en.archiveName("split",2,date),"Split-PDF-2-files-20260107-0904.zip");
  assert.equal(cn.archiveName("split",2,date),"拆分-PDF-2份-20260107-0904.zip");
  assert.equal(en.archiveName(null,2,date),"PDF-tools-2-files-20260107-0904.zip");
  assert.equal(en.archiveName("../PRIVATE","SECRET",date),"PDF-tools-results-20260107-0904.zip");
  en.tools.push({id:"odd",name:"../\u202e:CON\\?*|<>\0"+"字".repeat(180)});
  const safe=en.archiveName("odd",65535,date);
  assert.match(safe,/^CON-字{20}-65535-files-20260107-0904\.zip$/);
  assert.ok(Buffer.byteLength(safe)<128);
});
test("common size, OCR, omitted-note and layout messages are localized only on display",()=>{
  const en=mount(),cn=mount(true);
  const notes=[
    ["未减小，已返回原文件。无损模式只优化内容流和重复对象，保留原始图片。",/original file was returned.*Lossless/],
    ["体积减小 21.5%。检查到 12 张图片，已压缩 8 张。",/21\.5%.*12.*8/],
    ["原件空间占比（部分统计） · 图片及蒙版 38.0%，字体 51.2%，文字及矢量指令 3.1%，其他及结构 7.7%",/partial.*38\.0%.*51\.2%.*3\.1%.*7\.7%/],
    ["第 31 页超过 OCR 页数上限，已保留原图。",/Page 31.*OCR page limit.*original image/],
    ["第 9 页有 3 处 OCR 文字置信度低，请对照原件。",/Page 9.*Low-confidence OCR.*3/],
    ["第 2 页OCR 选框未识别到文字，已保留原图。",/Page 2.*no text inside the region/],
    ["每批最多检查 30 页图片文字，其余图片未执行 OCR，请分批核对。",/OCR.*30 pages/],
    ["第 7 页本机 OCR 引擎或语言包不可用，已保留原图。",/Page 7.*OCR engine.*language pack/],
    ["另有 13 条提示，请复核结果。",/13 more notes were omitted/],
    ["第 3 页可计入合计的金额 9 笔，待核对 2 笔。数值格批注保留原文。",/Page 3.*9.*review.*2/],
    ["工作表文件 2 · B2、B3 共 2 个公式缺少缓存，仅显示公式或占位提示。本机不执行公式，请复核。",/Worksheet 2.*B2, B3.*Missing cached values/],
    ["主文档中，第 2 页有内链将移除，第 7 页不在同一输出文件。",/Main document · Page 2 · .*link.*page 7/],
    ["分割后优先按原坐标定位，缺少完整坐标的链接和书签默认跳到匹配的末片。",/last matching tile/],
    ["内置简化排版 · 输出 5 页",/Built-in renderer.*5/]
  ];
  const raw=notes.map(([s])=>s);
  const headers=new Headers({"X-PDF-Notes":encodeURIComponent(JSON.stringify([...raw,42,null]))});
  assert.deepEqual(en.outputNotes(headers),raw);
  for(const [source,pattern] of notes){
    const text=en.displayNote(source);
    assert.match(text,pattern);
    assert.doesNotMatch(text,/[\u3400-\u9fff]/);
    assert.equal(cn.displayNote(source),source);
  }
  assert.deepEqual(en.outputNotes(new Headers({"X-PDF-Notes":"%E0%A4"})),[]);
  assert.equal(en.displayNote("Unrecognized warning"),"Unrecognized warning");
  assert.equal(en.displayNote("新版本提示"),"新版本提示");
});
test("translated review buttons still locate the source page from the raw note",()=>{
  const api=mount(),job={action:"stamp",result:{}};
  const button=api.reviewNote(job,"文件 2 第 17 页图章可能遮挡金额、签字区，请核对位置。");
  assert.equal(button.tag,"button");
  assert.match(button.textContent,/Review .*File 2.*Page 17.*stamp.*amounts.*signature areas/);
  button.onclick();
  assert.deepEqual(api.opened,[[job,17,button.textContent.slice("Review › ".length)]]);
});

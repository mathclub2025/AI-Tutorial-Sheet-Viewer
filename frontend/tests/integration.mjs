import assert from "node:assert/strict";
import { spawn } from "node:child_process";

const origin = process.env.TEST_ORIGIN || "http://127.0.0.1:3100";
const manageServer = !process.env.TEST_ORIGIN;

async function waitForReady(url, timeoutMs = 30000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(url);
      if (res.status < 500) return;
    } catch {
      // Server not listening yet
    }
    await new Promise((r) => setTimeout(r, 300));
  }
  throw new Error(`Server at ${url} did not become ready within ${timeoutMs}ms`);
}

let serverProc = null;
let serverLogs = "";
if (manageServer) {
  serverProc = spawn("npx", ["next", "start", "-p", "3100", "-H", "127.0.0.1"], {
    stdio: ["ignore", "pipe", "pipe"],
    env: { ...process.env, PORT: "3100" },
  });
  serverProc.stdout.on("data", (d) => { serverLogs += d.toString(); });
  serverProc.stderr.on("data", (d) => { serverLogs += d.toString(); });
}

try {
  if (manageServer) {
    await waitForReady(`${origin}/`, 30000);
  }
  await runTests();
} catch (err) {
  if (serverLogs) {
    console.error("--- Server Output ---\n" + serverLogs);
  }
  console.error(err);
  process.exitCode = 1;
} finally {
  if (serverProc && !serverProc.killed) {
    serverProc.kill("SIGTERM");
  }
}

async function runTests() {
let cookie = "";
async function request(path, method = "GET", body, expected = 200, authenticated = true) {
  const response = await fetch(`${origin}/api/backend/${path}`, { method,
    headers: { Origin: origin, "Content-Type": "application/json", ...(authenticated && cookie ? { Cookie: cookie } : {}) },
    body: body === undefined ? undefined : JSON.stringify(body) });
  const data = await response.json();
  assert.equal(response.status, expected, `${method} ${path}: ${JSON.stringify(data)}`);
  return { response, data };
}
await request("auth/me", "GET", undefined, 401);
const crossOrigin = await fetch(`${origin}/api/backend/auth/login`, {method:"POST", headers:{Origin:"https://untrusted.invalid","Content-Type":"application/json"},body:"{}"});
assert.equal(crossOrigin.status,403);
await request("internal/v1/metrics", "GET", undefined, 404);
const login = await request("auth/login", "POST", {email:"admin@example.edu", password:"local-test-password"});
assert.equal(login.data.access_token, undefined, "Bearer token must not enter client JSON");
assert.match(login.response.headers.get("set-cookie"), /HttpOnly/i);
assert.match(login.response.headers.get("set-cookie"), /SameSite=strict/i);
cookie = login.response.headers.get("set-cookie").split(";")[0];
await request("auth/me");
const bytes = Buffer.from("%PDF-1.4\nLocal integration fixture\n%%EOF");
const metadata = {client_upload_key:crypto.randomUUID(),filename:"integration.pdf",content_type:"application/pdf",size_bytes:bytes.length,title:"Integration test",document_type:"tutorial_sheet",source_type:"tutorial",subject:"Mathematics",module:"Module 1",process:true};
const {data: upload} = await request("admin/uploads", "POST", metadata, 201);
const put = await fetch(upload.upload_url,{method:"PUT",headers:upload.required_headers,body:bytes});
assert.equal(put.status,200);
const {data: confirmed} = await request(`admin/uploads/${upload.id}/confirm`,"POST",{});
const {data: repeated} = await request(`admin/uploads/${upload.id}/confirm`,"POST",{});
assert.equal(confirmed.document_id,repeated.document_id);
const doc = confirmed.document_id;
const {data: page} = await request(`admin/questions?document_id=${doc}`);
assert.equal(page.items.length,1);
let q = page.items[0];
const path = `admin/questions/${q.id}`;
const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=", "base64");
const {data: imageUpload} = await request("admin/assets/uploads", "POST", {client_upload_key:crypto.randomUUID(),filename:"crop.png",content_type:"image/png",size_bytes:png.length,document_id:doc,document_version:q.document_version,kind:"question_image"},201);
assert.equal((await fetch(imageUpload.upload_url,{method:"PUT",headers:imageUpload.required_headers,body:png})).status,200);
const {data: imageConfirmed} = await request(`admin/uploads/${imageUpload.id}/confirm`,"POST",{});
({data:q}=await request(path,"PATCH",{expected_revision:q.revision,question_asset_id:imageConfirmed.asset_id}));
const previewImage = await fetch(`${origin}/api/assets/${imageConfirmed.asset_id}`,{headers:{Cookie:cookie},redirect:"manual"});
assert.equal(previewImage.status,307);
assert.deepEqual(Buffer.from(await (await fetch(previewImage.headers.get("location"))).arrayBuffer()),png);
const oldRevision=q.revision;
({data:q}=await request(path,"PATCH",{expected_revision:q.revision,text:"Differentiate x squared integration example",topics:["Calculus","Derivatives"],difficulty:"easy"}));
await request(path,"PATCH",{expected_revision:oldRevision,text:"stale"},409);
({data:q}=await request(path+"/review","POST",{expected_revision:q.revision,status:"pending_review",flagged:true,note:"Verify solution"}));
assert.equal((await request(path)).data.flag_note,"Verify solution");
({data:q}=await request(path+"/review","POST",{expected_revision:q.revision,status:"approved"}));
await request(`admin/documents/${doc}/publication`,"POST",{visibility:"public"});
let search=(await request("search","POST",{query:"differentiate",limit:20},200,false)).data;
let hit=search.items.find(x=>x.question.id===q.id).question;
assert.equal(hit.official_solution,null,"Question approval must not approve its solution");
assert.equal(hit.difficulty,"easy");
({data:q}=await request(path+"/review","POST",{expected_revision:q.revision,status:"approved",approve_solution:true}));
search=(await request("search/semantic","POST",{query:"differentiate",limit:20},200,false)).data;
assert.equal(search.items.find(x=>x.question.id===q.id).question.official_solution,"2x");
await request(`questions/${q.id}/assets`,"GET",undefined,200,false);
await request(`admin/documents/${doc}/publication`,"POST",{visibility:"private"});
await request(`questions/${q.id}`,"GET",undefined,404,false);
await request("auth/logout","POST",{});
await request("auth/me","GET",undefined,401);
console.log("PASS: gateway boundaries, secure session, signed upload, replay-safe confirmation, review, flags, conflicts, separate solution approval, publication, semantic search, unpublishing and logout.");
}

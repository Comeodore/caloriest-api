'use strict';
// READ-ONLY Firestore export. First: firebase auth:export OUT/auth-users.json --format=json; this program seals that file too.
// Access method = firebase/scripts/seed-today.js (CLI access token, in memory only).
const fs=require('fs'),path=require('path'),os=require('os');
const OUT=process.argv[2]; const P='caloriest-febf1';
const token=require(path.join(os.homedir(),'.config','configstore','firebase-tools.json'))?.tokens?.access_token;
if(!token){console.error('no CLI access token');process.exit(1)}
const ROOT=`projects/${P}/databases/(default)/documents`, B='https://firestore.googleapis.com/v1/';
let reads=0,calls=0;
async function call(url,body){calls++;const r=await fetch(url,{method:body?'POST':'GET',headers:{Authorization:`Bearer ${token}`,'Content-Type':'application/json'},body:body&&JSON.stringify(body)});
 const t=await r.text(); if(!r.ok) throw new Error(`HTTP ${r.status} ${t.slice(0,300)}`); return JSON.parse(t)}
async function colls(parent){let out=[],pt;do{const r=await call(`${B}${parent}:listCollectionIds`,{pageSize:300,...(pt?{pageToken:pt}:{})});out.push(...(r.collectionIds||[]));pt=r.nextPageToken}while(pt);return out}
async function docs(parent,c){let out=[],pt;do{const u=new URL(`${B}${parent}/${encodeURIComponent(c)}`);u.searchParams.set('pageSize','300');u.searchParams.set('showMissing','true');if(pt)u.searchParams.set('pageToken',pt);const r=await call(u);out.push(...(r.documents||[]));pt=r.nextPageToken;reads+=(r.documents||[]).length;if(reads>20000)throw new Error('read cap')}while(pt);return out}
// Every user has a line for each of these, also one of 0 documents: a file and its line that are both missing must not
// look like a person who had nothing. import.py and checks.py ask for the same names.
const REQUIRED=['private','weights','foods','ingredients','dishes','diary'];
const summary=[];
async function walk(parent,rel){const listed=await colls(parent);
 for(const c of new Set([...listed,...(rel.length===2&&rel[0]==='users'?REQUIRED:[])])){const ds=listed.includes(c)?await docs(parent,c):[];const missing=ds.filter(d=>!d.createTime).length;
  const file=path.join(OUT,...rel,c+'.json');fs.mkdirSync(path.dirname(file),{recursive:true,mode:0o700});const text=JSON.stringify(ds,null,1);fs.writeFileSync(file,text,{mode:0o600});
  summary.push({path:[...rel,c].join('/'),docs:ds.length-missing,missingParents:missing,sha256:require('crypto').createHash('sha256').update(text).digest('hex')});
  // subcollections of every document are listed, not assumed
  const q=[...ds];await Promise.all(Array.from({length:8},async()=>{while(q.length){const d=q.pop();const id=d.name.split('/').pop();await walk(d.name.split('/').map((s,i)=>i<5?s:encodeURIComponent(s)).join('/'),[...rel,c,id])}}));
}}
const AUTH=path.join(OUT,'auth-users.json');
if(!fs.existsSync(AUTH)){console.error('auth-users.json is not in '+OUT);process.exit(1)}
walk(ROOT,[]).then(()=>{
 const files={'auth-users.json':require('crypto').createHash('sha256').update(fs.readFileSync(AUTH)).digest('hex')};summary.sort((a,b)=>a.path<b.path?-1:1);fs.writeFileSync(path.join(OUT,'_summary.json'),JSON.stringify({at:new Date().toISOString(),reads,calls,files,summary},null,1),{mode:0o600});
 console.log({reads,calls});for(const s of summary)console.log(s.path.replace(/([A-Za-z0-9]{6})[A-Za-z0-9]{22}/,'$1'),s.docs,s.missingParents)}).catch(e=>{console.error(e.message);process.exit(1)});

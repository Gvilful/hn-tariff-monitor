#!/usr/bin/env bash
# 把 site/ 发布到 GitHub Pages，拿到永久地址 https://<用户名>.github.io/<仓库>/
#
# 用法：
#   ./run.sh ghpages                 # 自动推导用户名/仓库名
#   ./run.sh ghpages <用户名>/<仓库>  # 明确指定
#
# 需要的环境变量（写在 .env 里即可）：
#   GH_TOKEN  —— GitHub Personal Access Token，classic 勾 repo+workflow，或 fine-grained 勾
#                Repository permissions → Contents: Read and write, Pages: Read and write
#   GH_REPO   —— 可选，等同 <用户名>/<仓库>
set -u
cd "$(dirname "$0")/.." || exit 1

# ---- 读 .env（bash 不会自动读）----
if [ -f .env ]; then
  while IFS= read -r line; do
    case "$line" in \#*|"") continue ;; esac
    key=${line%%=*}; val=${line#*=}; val=${val%%\#*}
    val=$(printf '%s' "$val" | sed -e 's/^["'"'"']//' -e 's/["'"'"']$//' -e 's/[[:space:]]*$//')
    [ -n "$key" ] && [ -z "${!key:-}" ] && export "$key=$val"
  done < .env
fi

TOKEN="${GH_TOKEN:-}"
API_BASE="${GH_API_BASE:-https://api.github.com}"   # 默认官方；测试或 GHES 可改
export API_BASE
TARGET="${1:-${GH_REPO:-}}"

if [ -z "$TOKEN" ]; then
  cat <<'EOS'
[ghpages] 缺少 GitHub Token，无法发布。

  推荐 fine-grained token（权限最小，只影响这一个仓库）：
  1. 打开 https://github.com/settings/personal-access-tokens/new
  2. Token name 随便填（如 hn-tariff-monitor），Expiration 选 90 天或更长
  3. Repository access 选 "Only select repositories" → 勾 hn-tariff-monitor
  4. Repository permissions 按下面四项设置，其余保持 No access：
         Contents        → Read and write   （必须，用来推文件）
         Pages           → Read and write   （可选，只在首次启用/改分支时需要）
         Metadata        → Read-only        （勾了上面两项后自动包含）
         Workflows       → No access        （不需要）
  5. 点 Generate token，复制那串 github_pat_ 开头的字符（只显示一次）
  6. 写进项目根目录的 .env：

         GH_TOKEN=github_pat_你复制的那串

     也可以不手动编辑，用脚本安全写入（会先校验再落盘）：

         python3 scripts/set_token.py --repo 你的用户名/hn-tariff-monitor

  7. 重新执行：./run.sh ghpages

  注：Pages 那项没勾也能发布成功——只要仓库的 Pages 已经指向 gh-pages 分支，
      脚本会读取现状并跳过写入。只有首次启用或要改分支时才真的需要写权限。

EOS
  exit 2
fi

api() { # api <method> <path> [body]
  # 安全：token 只经环境变量 GH_T 传给 node，绝不放进 argv
  # （argv 对本机任何进程 ps 可见，环境变量仅同用户可读 /proc/<pid>/environ）
  local m="$1" p="$2" b="${3:-}"
  local ua='hn-tariff-monitor'
  if [ -n "$b" ]; then
    GH_T="$TOKEN" node -e '
      const [m,p,b]=process.argv.slice(1);
      const t=process.env.GH_T;
      fetch(process.env.API_BASE+p,{method:m,headers:{"Authorization":"Bearer "+t,"User-Agent":"hn-tariff-monitor","Accept":"application/vnd.github+json","Content-Type":"application/json"},body:b||undefined})
        .then(async r=>{process.stdout.write(JSON.stringify({status:r.status,body:await r.text()}))})
        .catch(e=>{process.stdout.write(JSON.stringify({status:0,body:String(e)}))});
    ' "$m" "$p" "$b"
  else
    GH_T="$TOKEN" node -e '
      const [m,p]=process.argv.slice(1);
      const t=process.env.GH_T;
      fetch(process.env.API_BASE+p,{method:m,headers:{"Authorization":"Bearer "+t,"User-Agent":"hn-tariff-monitor","Accept":"application/vnd.github+json"}})
        .then(async r=>{process.stdout.write(JSON.stringify({status:r.status,body:await r.text()}))})
        .catch(e=>{process.stdout.write(JSON.stringify({status:0,body:String(e)}))});
    ' "$m" "$p"
  fi
}

echo "[ghpages] 校验 token ..."
WHO=$(api GET /user)
WSTATUS=$(printf '%s' "$WHO" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{try{console.log(JSON.parse(s).status)}catch(e){console.log(0)}})')
if [ "$WSTATUS" != "200" ]; then
  WBODY=$(printf '%s' "$WHO" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{try{console.log(JSON.parse(s).body.slice(0,200))}catch(e){console.log(s.slice(0,200))}})')
  echo "[ghpages] token 无效（HTTP $WSTATUS）：$WBODY"
  echo "[ghpages] 检查：① token 是否复制完整 ② 是否已过期"
  echo "[ghpages]       ③ Repository access 里有没有勾上 $TARGET"
  echo "[ghpages]       ④ Contents 权限是否给了 Read and write"
  exit 3
fi
USER=$(printf '%s' "$WHO" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{console.log(JSON.parse(JSON.parse(s).body).login)})')
echo "[ghpages] 已认证为：$USER"

if [ -z "$TARGET" ]; then
  TARGET="$USER/hn-tariff-monitor"
fi
REPO="${TARGET#*/}"
echo "[ghpages] 目标仓库：$TARGET"

# ---- 建仓库（已存在则继续）----
CHK=$(api GET "/repos/$TARGET")
CSTATUS=$(printf '%s' "$CHK" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{try{console.log(JSON.parse(s).status)}catch(e){console.log(0)}})')
if [ "$CSTATUS" = "404" ]; then
  echo "[ghpages] 仓库不存在，创建 ..."
  # auto_init=true：让 GitHub 建库时就带一次初始提交。
  # 空仓库（0 次提交）下 Git Data API 一律返回 409 "Git Repository is empty"，
  # 后面的 blob 上传会全挂，所以这里必须先有初始提交。
  CR=$(api POST /user/repos "{\"name\":\"$REPO\",\"description\":\"湖南移动资费监控\",\"auto_init\":true,\"private\":false}")
  CS=$(printf '%s' "$CR" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{try{console.log(JSON.parse(s).status)}catch(e){console.log(0)}})')
  if [ "$CS" != "201" ]; then
    echo "[ghpages] 建仓库失败（HTTP $CS）：$(printf '%s' "$CR" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{try{console.log(JSON.parse(s).body.slice(0,300))}catch(e){console.log(s.slice(0,300))}})')"
    exit 3
  fi
  echo "[ghpages] 仓库已建：https://github.com/$TARGET"
elif [ "$CSTATUS" = "200" ]; then
  echo "[ghpages] 仓库已存在，复用"
else
  echo "[ghpages] 查询仓库异常（HTTP $CSTATUS）"
  exit 3
fi

# ---- 确保仓库里有至少一次提交 ----
# 空仓库（0 次提交）下 Git Data API（blobs/trees/commits）全部返回
# 409 "Git Repository is empty"，必须先塞一次提交把仓库激活。
# 用 Contents API 建 README.md，它在空仓库上是可以工作的。
EMPTY=$(api GET "/repos/$TARGET/git/ref/heads/main")
ESTATUS=$(printf '%s' "$EMPTY" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{try{console.log(JSON.parse(s).status)}catch(e){console.log(0)}})')
if [ "$ESTATUS" = "409" ] || [ "$ESTATUS" = "404" ]; then
  echo "[ghpages] 仓库为空，先建初始提交 ..."
  README_B64=$(printf '# 湖南移动资费监控\n\n站点由 scripts/publish_github_pages.sh 自动发布到 gh-pages 分支。\n' | base64 | tr -d '\n')
  INI=$(api PUT "/repos/$TARGET/contents/README.md" "{\"message\":\"初始化仓库\",\"content\":\"$README_B64\",\"branch\":\"main\"}")
  ISTATUS=$(printf '%s' "$INI" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{try{console.log(JSON.parse(s).status)}catch(e){console.log(0)}})')
  if [ "$ISTATUS" = "201" ] || [ "$ISTATUS" = "200" ]; then
    echo "[ghpages] 初始提交已建"
    sleep 2
  else
    echo "[ghpages] 建初始提交失败（HTTP $ISTATUS）：$(printf '%s' "$INI" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{try{console.log(JSON.parse(s).body.slice(0,300))}catch(e){console.log(s.slice(0,300))}})')"
    exit 4
  fi
fi

# ---- 先定地址、写真相源、重建数据，再上传 ----
# 顺序很关键：site/data/*.json 是要被上传的内容，
# 如果先上传再改地址重建，Pages 上那份里的 site_url 就会一直是旧域名。
URL="https://${USER}.github.io/${REPO}/"
URL_NOSLASH="${URL%/}"
printf '# 站点地址（唯一真相源）\n# 优先级：环境变量 SITE_URL > 本文件 > config.json 的 site_url\n# 改完执行：./run.sh build && ./run.sh checksite\n%s\n' "$URL_NOSLASH" > deploy/site_url.txt
echo "[ghpages] 站点地址已写入 deploy/site_url.txt"
PYTHONPATH=src python3 -u -m hntariff.main --build >/dev/null 2>&1 && echo "[ghpages] 站点数据已按新地址重建"
# 兜底自检：确认待上传的 latest.json 里确实是新地址
UPLOAD_URL=$(PYTHONPATH=src python3 -c 'import json;print(json.load(open("site/data/latest.json")).get("site_url",""))' 2>/dev/null)
if [ "$UPLOAD_URL" != "$URL_NOSLASH" ]; then
  echo "[ghpages] 警告：待发布数据里的 site_url 是「$UPLOAD_URL」，与目标地址不一致"
fi

# ---- 准备发布目录：site/ + .nojekyll ----
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
cp -a site/. "$STAGE"/
# .nojekyll 关掉 Jekyll（避免下划线开头文件被忽略）。
# 注意必须写至少 1 字节：GitHub blob API 对空 content 返回 422。
printf '\n' > "$STAGE/.nojekyll"
echo "[ghpages] 待发布文件 $(find "$STAGE" -type f | wc -l) 个"

# ---- 用 Git Data API 一次性提交（不需要 git push 凭据）----
BRANCH="gh-pages"
echo "[ghpages] 上传文件 ..."
GH_T="$TOKEN" node - "$TARGET" "$STAGE" "$BRANCH" <<'NODE'
const fs=require('fs'), path=require('path');
const [repo, stage, branch]=process.argv.slice(2);
const token=process.env.GH_T;
const api=async(m,p,b)=>{
  const r=await fetch((process.env.API_BASE||'https://api.github.com')+p,{method:m,headers:{'Authorization':'Bearer '+token,'User-Agent':'hn-tariff-monitor','Accept':'application/vnd.github+json','Content-Type':'application/json'},body:b?JSON.stringify(b):undefined});
  const t=await r.text(); let j=null; try{j=JSON.parse(t)}catch(e){}
  if(!r.ok) throw new Error(m+' '+p+' → '+r.status+' '+(t||'').slice(0,300));
  return j;
};
(async()=>{
  const files=[];
  (function walk(d,pre){
    for(const e of fs.readdirSync(d,{withFileTypes:true})){
      const full=path.join(d,e.name);
      const rel=pre?pre+'/'+e.name:e.name;
      if(e.isDirectory()) walk(full,rel); else files.push([rel,full]);
    }
  })(stage,'');
  console.log('  本地文件',files.length,'个');

  // 建 blob
  const blobs=[];
  let skipped=[];
  for(const [rel,full] of files){
    const bin=fs.readFileSync(full);
    if(bin.length===0){ skipped.push(rel); continue; }  // 空文件 GitHub 不接受
    const isText=/\.(html|css|js|json|txt|svg|md)$/i.test(rel);
    const b=await api('POST','/repos/'+repo+'/git/blobs',{
      content: isText ? bin.toString('utf8') : bin.toString('base64'),
      encoding: isText ? 'utf-8' : 'base64'
    });
    blobs.push({path:rel, mode:'100644', type:'blob', sha:b.sha});
  }
  if(skipped.length) console.log('  跳过空文件:',skipped.join(', '));
  console.log('  blob 上传完成（'+blobs.length+' 个）');
  if(!blobs.length) throw new Error('没有可上传的文件，site/ 是空的？');

  // 建 tree
  const tree=await api('POST','/repos/'+repo+'/git/trees',{tree:blobs});

  // 拿/不拿父提交
  let parents=[];
  try{
    const ref=await api('GET','/repos/'+repo+'/git/ref/heads/'+branch);
    parents=[ref.object.sha];
    console.log('  复用分支',branch);
  }catch(e){
    console.log('  新建分支',branch);
  }

  const commit=await api('POST','/repos/'+repo+'/git/commits',{
    message:'发布湖南移动资费监控站点 '+new Date().toISOString(),
    tree:tree.sha, parents
  });
  console.log('  commit',commit.sha.slice(0,10));

  // 更新或创建 ref
  if(parents.length){
    await api('PATCH','/repos/'+repo+'/git/refs/heads/'+branch,{sha:commit.sha,force:true});
  }else{
    await api('POST','/repos/'+repo+'/git/refs',{ref:'refs/heads/'+branch,sha:commit.sha});
  }
  console.log('  分支已更新');
})().catch(e=>{console.error('[ghpages] 上传失败：'+e.message);process.exit(1)});
NODE
UP=$?
if [ "$UP" != "0" ]; then
  echo "[ghpages] 文件上传失败，未启用 Pages"
  exit 4
fi

# ---- 确认 Pages 配置 ----
# 先 GET 看现状：已经指向 gh-pages 就不要再去 POST/PUT。
#
# 实测结论（2026-11-29，fine-grained token）：
#   GET  /repos/:o/:r/pages        只要 Contents:Read 就够（读配置）
#   POST /repos/:o/:r/pages        要求 pages=write + **administration=write**
#                                  （响应头 x-accepted-github-permissions 明写）
#   PUT  /repos/:o/:r/pages        要求 pages=write + **administration=write**
#   POST /repos/:o/:r/pages/builds 要求 pages=write
# 也就是说：**创建** Pages 站点这一步，光有 Pages:Read and write 还不够，
# 还得额外给 Administration:Read and write —— 而多数人建 token 时不会勾它。
# 既然如此，"已经配好了就别去写" 就尤其重要：否则一个配置完全正常的站点，
# 会因为这一步 403 而让整个发布看起来失败了（纯误报）。
jget() { # jget <api()的返回> <字段路径，用点分隔>
  # api() 的返回形如 {"status":200,"body":"<原始响应文本>"}，先剥一层 body 再取字段
  printf '%s' "$1" | node -e '
    let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{
      let o={};try{o=JSON.parse(s)}catch(e){console.log("");return}
      if(o && typeof o.body==="string"){
        try{o=JSON.parse(o.body)}catch(e){o={}}
      }
      const path=process.argv[1].split(".");
      let v=o;for(const k of path){if(v==null){v=undefined;break}v=v[k]}
      console.log(v===undefined||v===null?"":String(v));
    })' "$2"
}

echo "[ghpages] 检查 GitHub Pages 配置 ..."
PG=$(api GET "/repos/$TARGET/pages")
PS=$(jget "$PG" status)
CUR_BRANCH=$(jget "$PG" source.branch)
CUR_PATH=$(jget "$PG" source.path)
# api() 把 HTTP 码塞进 JSON 的 status 字段，会和 Pages 自身的 status 混淆，单独取一次
PG_CODE=$(printf '%s' "$PG" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{try{console.log(JSON.parse(s).status)}catch(e){console.log(0)}})')

if [ "$PG_CODE" = "404" ]; then
  # 从没配过 Pages —— 这时必须写权限
  echo "[ghpages] 尚未启用，正在启用 ..."
  PG=$(api POST "/repos/$TARGET/pages" '{"source":{"branch":"gh-pages","path":"/"}}')
  PS=$(printf '%s' "$PG" | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{try{console.log(JSON.parse(s).status)}catch(e){console.log(0)}})')
  if [ "$PS" = "201" ] || [ "$PS" = "200" ]; then
    echo "[ghpages] Pages 已启用"
  elif [ "$PS" = "403" ]; then
    echo "[ghpages] ✗ 无法自动创建 Pages 站点：这一步需要 administration=write 权限"
    echo "[ghpages]   注意：即使 token 已给 Pages → Read and write，创建站点仍会 403，"
    echo "[ghpages]   因为 GitHub 对 POST /pages 额外要求 Administration → Read and write。"
    echo "[ghpages]   ★ 不用改 token，30 秒手动开一次即可（只需一次）："
    echo "[ghpages]     https://github.com/$TARGET/settings/pages"
    echo "[ghpages]     → Build and deployment → Source 选 Deploy from a branch"
    echo "[ghpages]     → 分支选 $BRANCH、目录 / (root) → Save"
    echo "[ghpages]   然后重跑 ./run.sh ghpages（之后就不会再走这一步了）"
    exit 5
  else
    echo "[ghpages] 启用 Pages 异常（HTTP $PS）：$(jget "$PG" body)"
    exit 5
  fi
elif [ "$CUR_BRANCH" = "$BRANCH" ] && [ "$CUR_PATH" = "/" ]; then
  echo "[ghpages] Pages 已指向 $BRANCH 分支（status=$PS），无需修改"
else
  # 已启用但指向别处 —— 需要写权限
  echo "[ghpages] Pages 当前指向 ${CUR_BRANCH:-?}/$CUR_PATH，改为 $BRANCH ..."
  PG2=$(api PUT "/repos/$TARGET/pages" '{"source":{"branch":"gh-pages","path":"/"}}')
  P2S=$(jget "$PG2" status)
  if [ "$P2S" = "204" ] || [ "$P2S" = "200" ]; then
    echo "[ghpages] Pages 源已更新到 $BRANCH 分支"
  elif [ "$P2S" = "403" ]; then
    # 实测（2026-11-29）：PUT /pages 与 POST /pages 一样，
    # 响应头都是 x-accepted-github-permissions: pages=write,administration=write。
    # 也就是说 Pages → Read and write 已够、仍会 403，缺的是 administration。
    echo "[ghpages] ✗ 改不了 Pages 源：这一步和创建站点一样需要 administration=write"
    echo "[ghpages]   （Pages → Read and write 不够，实测 PUT 也返回 403）"
    echo "[ghpages]   ★ 不用改 token，手动改分支即可："
    echo "[ghpages]     https://github.com/$TARGET/settings/pages"
    echo "[ghpages]     → Source 选 Deploy from a branch → 分支 $BRANCH、目录 / (root) → Save"
    exit 5
  else
    echo "[ghpages] 更新 Pages 源返回 HTTP $P2S（若首次发布可忽略）"
  fi
fi

echo "[ghpages] 等待生效（一般 30–90 秒）..."
OK=0
WAIT="${GH_PAGES_WAIT:-45}"
for i in $(seq 1 "$WAIT"); do
  # 不只看 200：Pages 有 CDN 缓存，要等到线上那份数据里的 site_url 已是新地址才算真生效
  LIVE=$(node -e "
    fetch('${URL}data/latest.json',{cache:'no-store'}).then(async r=>{
      if(!r.ok){console.log('0|');return;}
      let j={};try{j=await r.json()}catch(e){}
      console.log('200|'+(j.site_url||''));
    }).catch(()=>console.log('0|'));
  ")
  CODE="${LIVE%%|*}"
  LIVE_URL="${LIVE#*|}"
  if [ "$CODE" = "200" ] && [ "$LIVE_URL" = "$URL_NOSLASH" ]; then
    OK=1; echo "[ghpages] 已生效：$URL"; break
  fi
  if [ "$CODE" = "200" ] && [ -n "$LIVE_URL" ] && [ "$LIVE_URL" != "$URL_NOSLASH" ]; then
    echo "[ghpages] 线上仍是旧地址（$LIVE_URL），等 CDN 刷新 ... ($i/$WAIT)"
  fi
  sleep 2
done
if [ "$OK" != "1" ]; then
  echo "[ghpages] 还没生效，可稍后自行访问：$URL"
  echo "[ghpages] 首次发布通常需要 1–3 分钟；若一直是旧地址，等 2 分钟后执行 ./run.sh checksite"
fi

echo "[ghpages] 完成，邮件按钮将指向：$URL"
exit 0

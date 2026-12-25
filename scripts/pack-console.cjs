// Build a single-file copy for offline presentations, including the sample traces.
const fs=require("node:fs");
const path=require("node:path");
const {createHash}=require("node:crypto");
const root=path.resolve(__dirname,"..");
const read=file=>fs.readFileSync(path.join(root,"console",file),"utf8").replace(/\r\n/g,"\n");
const hashes=[];
let html=read("index.html").replace('<link rel="stylesheet" href="style.css">',()=>"<style>"+read("style.css")+"</style>");
const scripts=[];
html=html.replace(/<script defer src="([a-z]+\.js)"><\/script>/g,(_,file)=>{
    const source=read(file);
    if (/<\/script/i.test(source)) throw Error("unexpected closing script tag");
    hashes.push("'sha256-"+createHash("sha256").update(source).digest("base64")+"'");
    scripts.push("<script>"+source+"</script>");
    return "";
});
if (scripts.length!==3) throw Error("unexpected console layout");
html=html.replace("script-src 'self'", "script-src "+hashes.join(" ")).replace("</body>",()=>scripts.join("\n")+"\n</body>");
fs.mkdirSync(path.join(root,"build"),{recursive:true});
const target=path.join(root,"build","RelayOS-Console.html");
fs.writeFileSync(target,html);
console.log(target);

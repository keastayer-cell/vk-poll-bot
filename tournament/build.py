"""Build the web version without the local rosters or local owner launcher."""

import re
import sys
from pathlib import Path

base = Path(__file__).parent
source = (base / "index.html").read_text()
source = source.replace('<script src="local-preview.js"></script>\n', "")
source = re.sub(r"players: \[[^\]]*\]", "players: []", source)
start = source.index("async function startTrial()")
end = source.index("function canEditResults()", start)
source = source[:start] + source[end:]
source = source.replace(
    'const localTrial = location.protocol === "file:";', "const localTrial = false;"
)
source = source.replace("else if (localTrial) startTrial();\nelse {", "else {")
source = source.replace("<title>Турнир дня · 10 декабря</title>", "<title>Турнир дня</title>")
# Keep the moderation sandbox out of normal releases.
if "--moderation" not in sys.argv:
    source = source.replace('const demo = cup === "demo";', 'const demo = false;')
    start = source.index("if (demo) {")
    end = source.index("} else {", start)
    source = source[:start] + source[end + len("} else "):]
bridge = (base / "vk-bridge.min.js").read_text()
source = source.replace(
    "<script>",
    "<script>\n"
    + bridge
    + "\n</script>\n<script>\nwindow.vkBridge.send('VKWebAppInit').catch(() => "
    + "console.warn('VK Bridge недоступен'));",
    1,
)
assert "local-preview.js" not in source and "localPreview" not in source
assert "startTrial" not in source and "players: [" + chr(34) not in source
(base / "web.html").write_text(source)

# Only this directory goes to VK Hosting. Never upload the server or trial data.
public = base / "build"
public.mkdir(exist_ok=True)
if any(item.name != "index.html" or item.is_symlink() for item in public.iterdir()):
    raise ValueError("Unexpected files in VK build directory")
assert source.count('const api = "./state";') == 1
vk = source.replace(
    'const api = "./state";', 'const api = "https://139.100.237.243/cup/state";'
).replace(
    'method: kind ?', 'credentials: "omit", referrerPolicy: "no-referrer", method: kind ?'
).replace(
    "Открой турнир из тестовой беседы ВК.",
    "Нет доступа. Открой приложение заново из ВК или обратись к организатору.",
)
(public / "index.html").write_text(vk)

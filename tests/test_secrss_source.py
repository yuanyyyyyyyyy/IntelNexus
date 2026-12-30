"""SecRSS 适配器回归：现网搜索页结构（li.list-item / keywords 参数）能解析出条目。"""
from intelnexus.core.search.sources import security_news_source as mod

SAMPLE_HTML = """
<ul class="list" id="article-list">
  <li class="list-item">
    <div class="info text-info">
      <h2 class="title">
        <a target="_blank" href="https://www.secrss.com/articles/97120">
          字节跳动某智能体项目严重漏洞已遭真实利用
        </a>
      </h2>
      <div class="meta">
        <div class="meta-left">
          <span class="tag"><a href="https://www.secrss.com/articles?tag=漏洞">漏洞</a></span>
          <span class="author"><a href="https://www.secrss.com/articles?author=安全内参">安全内参</a></span>
          <span class="time">6小时前</span>
        </div>
      </div>
      <p class="intro hidden-xs">
        <a target="_blank" href="https://www.secrss.com/articles/97120">
          有安全公司披露，攻击者正利用开源智能体项目 UI-TARS 的漏洞。
        </a>
      </p>
    </div>
  </li>
  <li class="list-item">
    <div class="info text-info">
      <h2 class="title"><a href="/articles/97093">第二条通告</a></h2>
      <p class="intro">摘要二</p>
    </div>
  </li>
</ul>
"""


class _Resp:
    def __init__(self, text):
        self.text = text
        self.status_code = 200

    def raise_for_status(self):
        pass


class _Sess:
    def __init__(self, text):
        self.text = text
        self.calls = []

    def get(self, url, **kw):
        self.calls.append((url, kw))
        return _Resp(self.text)


def test_secrss_uses_keywords_param_and_parses_list_items(monkeypatch):
    sess = _Sess(SAMPLE_HTML)
    monkeypatch.setattr(mod, "get_session", lambda proxies=None: sess)
    src = mod.SecurityNewsSource()
    out = src.search("漏洞", max_results=5)

    url, kw = sess.calls[0]
    assert url.endswith("/search")
    assert kw["params"] == {"keywords": "漏洞"}
    assert len(out) == 2

    first = out[0]
    assert first["title"] == "字节跳动某智能体项目严重漏洞已遭真实利用"
    assert first["url"] == "https://www.secrss.com/articles/97120"
    assert "UI-TARS" in first["description"]
    assert first["source"] == "SecRSS"
    assert first["metadata"]["tags"] == ["漏洞"]
    assert first["metadata"]["time_text"] == "6小时前"
    assert first["metadata"]["author"] == "安全内参"

    second = out[1]
    assert second["title"] == "第二条通告"
    assert second["url"] == "https://www.secrss.com/articles/97093"
    assert second["metadata"]["tags"] == []

package com.nickchen.mangaclub;

import android.app.Activity;
import android.app.DownloadManager;
import android.content.Context;
import android.content.Intent;
import android.graphics.Color;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.view.View;
import android.view.ViewGroup;
import android.view.Window;
import android.view.WindowManager;
import android.webkit.CookieManager;
import android.webkit.DownloadListener;
import android.webkit.URLUtil;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.Toast;

import org.json.JSONObject;

import java.io.InputStream;
import java.nio.charset.StandardCharsets;

/**
 * WebView 壳：加载后端 Web 服务（控制台 + 阅读器）。
 *
 * 这里做的都是「浏览器有、WebView 默认没有」的事，少一件体验就断：
 *
 *   1. 返回键     —— 必须持有 WebView 引用；原来用 findViewById(android.R.id.content)
 *                    取到的是 FrameLayout，canGoBack() 永远 false，按返回直接退出 App。
 *   2. 下载       —— WebView 默认点下载链接毫无反应。CBZ 打包下载全靠这里。
 *   3. target=_blank —— 控制台里「看书 →」是新窗口打开的，不接管就点了没反应。
 *   4. 全屏       —— 阅读器右上角的 ⛶ 走 requestFullscreen()，需要 onShowCustomView。
 *   5. 深色状态栏 —— 阅读器是黑底，浅色状态栏会割裂。
 */
public class MainActivity extends Activity {

    // 默认后端地址，打包前可改这里或放入 assets/config.json
    private static final String DEFAULT_URL = "https://clu.nickchen.dpdns.org";
    private static final String DEFAULT_TOKEN = "";
    private static final String DEFAULT_START = "/";

    private WebView web;
    private FrameLayout root;
    private View customView;
    private WebChromeClient.CustomViewCallback customCallback;
    private String homeUrl;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        root = new FrameLayout(this);
        root.setBackgroundColor(Color.parseColor("#0e1013"));
        setContentView(root);

        web = new WebView(this);
        root.addView(web, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);              // webui / 阅读器用 localStorage 存设置和进度
        s.setDatabaseEnabled(true);
        s.setLoadWithOverviewMode(true);
        s.setUseWideViewPort(true);
        s.setBuiltInZoomControls(true);
        s.setDisplayZoomControls(false);
        s.setSupportZoom(false);                   // 缩放交给页面自己做，避免和手势打架
        s.setTextZoom(100);                        // 系统字体放大不该把阅读器布局撑坏
        s.setCacheMode(WebSettings.LOAD_DEFAULT);
        s.setMediaPlaybackRequiresUserGesture(false);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP) {
            // 自建内网后端常是 http，图片代理也可能混用 http/https
            s.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);
        }
        s.setUserAgentString(s.getUserAgentString() + " MangaClub/1.1");

        // 新窗口（target=_blank）：不接管的话控制台里的「看书 →」点了没反应
        s.setSupportMultipleWindows(true);
        s.setJavaScriptCanOpenWindowsAutomatically(true);

        CookieManager.getInstance().setAcceptCookie(true);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP) {
            CookieManager.getInstance().setAcceptThirdPartyCookies(web, true);
        }

        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, String url) {
                // 站内链接留在 WebView；外链（申请 Key 之类）交给系统浏览器
                if (homeUrl != null && url.startsWith(baseOf(homeUrl))) {
                    return false;
                }
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)));
                } catch (Exception ignored) {
                }
                return true;
            }
        });

        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onCreateWindow(WebView view, boolean isDialog,
                                          boolean isUserGesture, android.os.Message resultMsg) {
                // 简单做法：不开新窗口，直接在当前 WebView 里打开
                WebView.HitTestResult r = view.getHitTestResult();
                if (r != null && r.getExtra() != null) {
                    view.loadUrl(r.getExtra());
                }
                return false;
            }

            @Override
            public void onShowCustomView(View v, CustomViewCallback callback) {
                if (customView != null) {          // 已经有一个全屏视图，先还原
                    callback.onCustomViewHidden();
                    return;
                }
                customView = v;
                customCallback = callback;
                v.setBackgroundColor(Color.BLACK);
                root.addView(v, new FrameLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
                web.setVisibility(View.GONE);
                applyImmersive(true);
            }

            @Override
            public void onHideCustomView() {
                if (customView == null) return;
                root.removeView(customView);
                customView = null;
                web.setVisibility(View.VISIBLE);
                applyImmersive(false);
                if (customCallback != null) {
                    customCallback.onCustomViewHidden();
                    customCallback = null;
                }
            }
        });

        // 下载：CBZ / ZIP 产物走系统下载器，带 Cookie（口令鉴权靠它）
        web.setDownloadListener(new DownloadListener() {
            @Override
            public void onDownloadStart(String url, String userAgent, String contentDisposition,
                                        String mimetype, long contentLength) {
                try {
                    String name = URLUtil.guessFileName(url, contentDisposition, mimetype);
                    DownloadManager.Request req = new DownloadManager.Request(Uri.parse(url));
                    req.setMimeType(mimetype);
                    req.addRequestHeader("User-Agent", userAgent);
                    String cookie = CookieManager.getInstance().getCookie(url);
                    if (cookie != null) req.addRequestHeader("Cookie", cookie);
                    req.setTitle(name);
                    req.setDescription("漫画下载");
                    req.setNotificationVisibility(
                            DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
                    req.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name);
                    DownloadManager dm = (DownloadManager) getSystemService(Context.DOWNLOAD_SERVICE);
                    if (dm != null) dm.enqueue(req);
                    Toast.makeText(MainActivity.this, "开始下载：" + name, Toast.LENGTH_SHORT).show();
                } catch (Exception e) {
                    Toast.makeText(MainActivity.this, "下载失败：" + e.getMessage(),
                            Toast.LENGTH_LONG).show();
                }
            }
        });

        String[] cfg = loadConfig();
        String base = cfg[0].endsWith("/") ? cfg[0] : cfg[0] + "/";
        String token = cfg[1];
        String start = cfg[2] == null || cfg[2].isEmpty() ? DEFAULT_START : cfg[2];
        if (!start.startsWith("/")) start = "/" + start;

        homeUrl = base;
        String target = base.substring(0, base.length() - 1) + start;
        if (token != null && !token.isEmpty()) {
            target += (start.contains("?") ? "&" : "?") + "t=" + token;
        }
        web.loadUrl(target);
    }

    /** 取 scheme://host:port，用来判断「是不是站内链接」。 */
    private static String baseOf(String url) {
        try {
            Uri u = Uri.parse(url);
            String port = u.getPort() > 0 ? (":" + u.getPort()) : "";
            return u.getScheme() + "://" + u.getHost() + port;
        } catch (Exception e) {
            return url;
        }
    }

    private void applyImmersive(boolean on) {
        Window w = getWindow();
        if (on) {
            w.addFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN);
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.KITKAT) {
                w.getDecorView().setSystemUiVisibility(
                        View.SYSTEM_UI_FLAG_FULLSCREEN
                                | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                                | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                                | View.SYSTEM_UI_FLAG_LAYOUT_STABLE);
            }
        } else {
            w.clearFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN);
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.KITKAT) {
                w.getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_VISIBLE);
            }
        }
    }

    @Override
    public void onBackPressed() {
        if (customView != null) {                  // 全屏看图中：先退全屏
            web.getWebChromeClient().onHideCustomView();
            return;
        }
        if (web != null && web.canGoBack()) {
            web.goBack();
            return;
        }
        // 已经在起始页：再按一次才退出，避免误触
        if (web != null && homeUrl != null && !homeUrl.equals(web.getUrl())) {
            web.loadUrl(homeUrl);
            return;
        }
        super.onBackPressed();
    }

    @Override
    protected void onPause() {
        if (web != null) web.onPause();
        super.onPause();
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (web != null) web.onResume();
    }

    @Override
    protected void onDestroy() {
        if (web != null) {
            root.removeView(web);
            web.destroy();
            web = null;
        }
        super.onDestroy();
    }

    private String[] loadConfig() {
        String url = DEFAULT_URL;
        String token = DEFAULT_TOKEN;
        String start = DEFAULT_START;
        try {
            InputStream is = getAssets().open("config.json");
            int size = is.available();
            byte[] buf = new byte[size];
            is.read(buf);
            is.close();
            JSONObject o = new JSONObject(new String(buf, StandardCharsets.UTF_8));
            if (o.has("url")) url = o.getString("url");
            if (o.has("token")) token = o.getString("token");
            if (o.has("start")) start = o.getString("start");
        } catch (Exception ignored) {
            // 没配置文件就用默认值
        }
        return new String[]{url, token, start};
    }
}

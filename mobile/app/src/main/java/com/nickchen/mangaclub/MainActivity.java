package com.nickchen.mangaclub;

import android.app.Activity;
import android.os.Bundle;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import org.json.JSONObject;

import java.io.InputStream;
import java.nio.charset.StandardCharsets;

public class MainActivity extends Activity {

    // 默认后端地址，打包前可改这里或放入 assets/config.json
    private static final String DEFAULT_URL = "https://clu.nickchen.dpdns.org";
    private static final String DEFAULT_TOKEN = "";

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        WebView web = new WebView(this);
        setContentView(web);

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);       // webui 用 localStorage 存口令
        s.setLoadWithOverviewMode(true);
        s.setUseWideViewPort(true);
        s.setBuiltInZoomControls(true);
        s.setDisplayZoomControls(false);
        s.setUserAgentString(s.getUserAgentString() + " MangaClub/1.0");

        web.setWebViewClient(new WebViewClient());
        web.setWebChromeClient(new WebChromeClient());

        String[] cfg = loadConfig();
        String url = cfg[0];
        String token = cfg[1];
        String target = url.endsWith("/") ? url : url + "/";
        if (token != null && !token.isEmpty()) {
            target += "?t=" + token;
        }
        web.loadUrl(target);
    }

    @Override
    public void onBackPressed() {
        // 让 WebView 自己处理返回键（在站内后退）
        WebView web = (WebView) findViewById(android.R.id.content);
        if (web != null && web.canGoBack()) {
            web.goBack();
        } else {
            super.onBackPressed();
        }
    }

    private String[] loadConfig() {
        String url = DEFAULT_URL;
        String token = DEFAULT_TOKEN;
        try {
            InputStream is = getAssets().open("config.json");
            int size = is.available();
            byte[] buf = new byte[size];
            is.read(buf);
            is.close();
            JSONObject o = new JSONObject(new String(buf, StandardCharsets.UTF_8));
            if (o.has("url")) url = o.getString("url");
            if (o.has("token")) token = o.getString("token");
        } catch (Exception ignored) {
            // 没配置文件就用默认值
        }
        return new String[]{url, token};
    }
}

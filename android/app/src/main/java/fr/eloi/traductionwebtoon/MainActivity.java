package fr.eloi.traductionwebtoon;

import android.app.Activity;
import android.app.DownloadManager;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.graphics.Typeface;
import android.net.Uri;
import android.os.Bundle;
import android.os.Environment;
import android.text.InputType;
import android.webkit.CookieManager;
import android.webkit.URLUtil;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

/** Compagnon de l'application PC : affiche sa bibliothèque et télécharge les chapitres. */
public class MainActivity extends Activity {
    private SharedPreferences prefs;
    private WebView web;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        prefs = getSharedPreferences("traduction-webtoon", MODE_PRIVATE);
        // Seule l'adresse du PC est gardée : le jeton ne reste que dans le cookie, qui expire.
        String address = prefs.getString("address", null);
        if (address == null) {
            showPairing(null);
        } else {
            open(address);
        }
    }

    @Override
    protected void onPause() {
        super.onPause();
        CookieManager.getInstance().flush();
    }

    private void showPairing(String error) {
        web = null;
        getWindow().getDecorView().setBackgroundColor(Color.rgb(242, 238, 228));
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        int pad = (int) (24 * getResources().getDisplayMetrics().density);
        box.setPadding(pad, pad, pad, pad);
        TextView title = new TextView(this);
        title.setText("Traduction Webtoon");
        title.setTextSize(40);
        title.setTypeface(Typeface.create("sans-serif-black", Typeface.NORMAL));
        title.setPadding(0, 0, 0, pad);
        title.setTextColor(Color.rgb(23, 21, 19));
        box.addView(title);
        TextView help = new TextView(this);
        help.setTextColor(Color.rgb(23, 21, 19));
        help.setText((error == null ? "" : error + "\n\n")
                + "Sur le PC : ouvrez Traduction Webtoon, Réglages, cochez « Autoriser le téléphone », "
                + "puis recopiez ici le lien affiché. Le téléphone doit être sur le même Wi-Fi.");
        EditText input = new EditText(this);
        input.setTextColor(Color.rgb(23, 21, 19));
        input.setHintTextColor(Color.rgb(109, 103, 94));
        input.setHint("http://192.168.x.x:8737/?token=…");
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        Button connect = new Button(this);
        connect.setText("Se connecter");
        connect.setBackgroundColor(Color.rgb(217, 56, 30));
        connect.setTextColor(Color.WHITE);
        connect.setOnClickListener(view -> {
            String link = input.getText().toString().trim();
            Uri uri = Uri.parse(link);
            if (!isLocalLink(uri) || !link.contains("token=")) {
                Toast.makeText(this, "Lien refusé : il doit être celui du PC sur votre réseau",
                        Toast.LENGTH_LONG).show();
                return;
            }
            prefs.edit().putString("address", "http://" + uri.getAuthority() + "/").apply();
            open(link);
        });
        box.addView(help);
        box.addView(input);
        box.addView(connect);
        setContentView(box);
    }

    /** Le lien du PC est en HTTP clair : accepté seulement vers une adresse du réseau local. */
    static boolean isLocalLink(Uri uri) {
        String host = uri.getHost();
        return "http".equals(uri.getScheme()) && host != null && (host.endsWith(".home")
                || host.matches("(10|192\\.168|172\\.(1[6-9]|2\\d|3[01])|100\\.(6[4-9]|[7-9]\\d|1[01]\\d|12[0-7]))(\\.\\d{1,3}){2,3}"));
    }

    private void open(String link) {
        if (!isLocalLink(Uri.parse(link))) {
            showPairing("Ce lien ne désigne pas le PC sur votre réseau.");
            return;
        }
        String authority = Uri.parse(link).getAuthority();
        web = new WebView(this);
        web.getSettings().setJavaScriptEnabled(true);
        web.getSettings().setAllowFileAccess(false);
        web.setWebChromeClient(new WebChromeClient());
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                // La vue reste sur le PC appairé.
                return !authority.equals(request.getUrl().getAuthority());
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request,
                    WebResourceError error) {
                if (request.isForMainFrame()) {
                    showPairing("PC injoignable : vérifiez que Traduction Webtoon est ouvert.");
                }
            }

            @Override
            public void onReceivedHttpError(WebView view, WebResourceRequest request,
                    WebResourceResponse response) {
                if (request.isForMainFrame() && response.getStatusCode() == 401) {
                    showPairing("Connexion expirée : recopiez le lien affiché sur le PC.");
                }
            }
        });
        web.setDownloadListener((url, agent, disposition, mime, length) -> {
            Uri source = Uri.parse(url);
            // Seuls les chapitres CBZ du PC appairé s'enregistrent sur le téléphone.
            if (!"http".equals(source.getScheme()) || !authority.equals(source.getAuthority())
                    || source.getPath() == null || !source.getPath().startsWith("/cbz/")) {
                return;
            }
            String name = URLUtil.guessFileName(url, disposition, "application/vnd.comicbook+zip")
                    .replaceAll("\\.[^.]*$", "") + ".cbz";
            DownloadManager.Request request = new DownloadManager.Request(Uri.parse(url))
                    .addRequestHeader("Cookie", CookieManager.getInstance().getCookie(url))
                    .setTitle(name)
                    .setNotificationVisibility(
                            DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                    .setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name);
            getSystemService(DownloadManager.class).enqueue(request);
            Toast.makeText(this, "Téléchargement : " + name, Toast.LENGTH_SHORT).show();
        });
        setContentView(web);
        web.loadUrl(link);
    }

    @Override
    public void onBackPressed() {
        if (web == null) {
            super.onBackPressed();
            return;
        }
        // Chaque écran de l'application a sa propre adresse : retour = écran précédent.
        if (web.canGoBack()) {
            web.goBack();
        } else {
            finish();
        }
    }
}

package kz.qala.app;

import android.os.Bundle;
import android.util.Log;

import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;
import com.getcapacitor.BridgeActivity;

import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;

/**
 * QALA — толық дербес қосымша.
 *
 * Бэкенд (Python stdlib сервер + SQLite) телефонның/ТВ-ның өзінде Chaquopy арқылы
 * іске қосылады. Веб-интерфейс сол жергілікті серверден (127.0.0.1:3000) жүктеледі.
 * Интернет тек сыртқы деректерге (ауа райы, жаңалықтар, курс, кино) қажет — оларсыз
 * да қосымша ашылады.
 */
public class MainActivity extends BridgeActivity {

    private static final String TAG = "QALA";
    private static final int PORT = 3000;

    @Override
    public void onCreate(Bundle savedInstanceState) {
        try {
            prepareFiles();
            startPythonServer();
            waitForServer(20000); // серверді дайын болғанша күтеміз (ақ экран болмас үшін)
        } catch (Exception e) {
            Log.e(TAG, "Embedded server bootstrap failed", e);
        }
        super.onCreate(savedInstanceState);
    }

    /** dist/ (веб-интерфейс) мен QalaKarta.zip-ті жазуға болатын қалтаға көшіреді. */
    private void prepareFiles() throws Exception {
        File root = getFilesDir();
        File verFile = new File(root, ".qala_ver");
        String ver = "1.0";
        boolean fresh = !verFile.exists() || !readText(verFile).trim().equals(ver);

        File dist = new File(root, "dist");
        if (fresh || !dist.exists()) {
            deleteRec(dist);
            copyAssetDir("public", dist); // Capacitor веб-ассеттерді осында салады
        }

        File karta = new File(root, "python_app/assets/QalaKarta.zip");
        if (fresh || !karta.exists()) {
            karta.getParentFile().mkdirs();
            copyAssetFile("qala/QalaKarta.zip", karta);
        }

        new File(root, "data").mkdirs();
        writeText(verFile, ver);
    }

    /** Python серверін жеке ағында іске қосады. */
    private void startPythonServer() {
        if (!Python.isStarted()) {
            Python.start(new AndroidPlatform(this));
        }
        final String rootPath = getFilesDir().getAbsolutePath();
        Thread t = new Thread(() -> {
            try {
                Python.getInstance().getModule("android_main")
                        .callAttr("start", rootPath, String.valueOf(PORT));
            } catch (Throwable e) {
                Log.e(TAG, "Python server thread error", e);
            }
        }, "qala-python-server");
        t.setDaemon(true);
        t.start();
    }

    /** 127.0.0.1:PORT байланыс қабылдағанша (немесе timeoutMs бітгенше) күтеді. */
    private void waitForServer(int timeoutMs) {
        long deadline = System.currentTimeMillis() + timeoutMs;
        while (System.currentTimeMillis() < deadline) {
            try (Socket s = new Socket()) {
                s.connect(new InetSocketAddress("127.0.0.1", PORT), 400);
                Log.i(TAG, "Embedded server is ready");
                return;
            } catch (Exception ignored) {
                try { Thread.sleep(200); } catch (InterruptedException ie) { return; }
            }
        }
        Log.w(TAG, "Embedded server not ready within timeout; loading anyway");
    }

    // ---- көмекші IO әдістері ----

    private void copyAssetDir(String assetPath, File dest) throws Exception {
        String[] children = getAssets().list(assetPath);
        if (children == null || children.length == 0) {
            copyAssetFile(assetPath, dest); // бұл — файл
            return;
        }
        dest.mkdirs();
        for (String child : children) {
            String childAsset = assetPath.isEmpty() ? child : assetPath + "/" + child;
            copyAssetDir(childAsset, new File(dest, child));
        }
    }

    private void copyAssetFile(String assetPath, File dest) throws Exception {
        dest.getParentFile().mkdirs();
        try (InputStream in = getAssets().open(assetPath);
             OutputStream out = new FileOutputStream(dest)) {
            byte[] buf = new byte[8192];
            int n;
            while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
        }
    }

    private static void deleteRec(File f) {
        if (f == null || !f.exists()) return;
        if (f.isDirectory()) {
            File[] kids = f.listFiles();
            if (kids != null) for (File k : kids) deleteRec(k);
        }
        f.delete();
    }

    private static String readText(File f) throws Exception {
        try (InputStream in = new java.io.FileInputStream(f)) {
            java.io.ByteArrayOutputStream bos = new java.io.ByteArrayOutputStream();
            byte[] buf = new byte[1024];
            int n;
            while ((n = in.read(buf)) > 0) bos.write(buf, 0, n);
            return bos.toString("UTF-8");
        }
    }

    private static void writeText(File f, String s) throws Exception {
        try (OutputStream out = new FileOutputStream(f)) {
            out.write(s.getBytes("UTF-8"));
        }
    }
}

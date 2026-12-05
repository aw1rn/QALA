package kz.qala.launcher

import android.app.Activity
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.view.View
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.widget.TextView
import android.widget.Toast
import androidx.recyclerview.widget.GridLayoutManager
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.Executors

/**
 * QALA Drive — CarPlay-стильдегі жеңіл лаунчер.
 *
 *  • WebView/Compose жоқ — классикалық View + RecyclerView, RAM аз.
 *  • HOME intent-filter арқылы әдепкі басты экран ретінде орнатылады.
 *  • Орнатылған қолданбаларды тізіп, ашады; таңдаулыларды сол жақ dock-қа
 *    ұстап тұрып бекітеді (long-press).
 */
class MainActivity : Activity() {

    private lateinit var clockView: TextView
    private lateinit var dateView: TextView
    private lateinit var grid: RecyclerView
    private lateinit var dock: RecyclerView
    private lateinit var dockHint: TextView

    private lateinit var gridAdapter: AppsAdapter
    private lateinit var dockAdapter: AppsAdapter

    private val io = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())

    private var allApps: List<AppInfo> = emptyList()
    private val pinned = LinkedHashSet<String>()

    private val timeFmt by lazy { SimpleDateFormat("HH:mm", Locale.getDefault()) }
    private val dateFmt by lazy { SimpleDateFormat("EEE, d MMM", Locale("kk")) }

    private val clockReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) = updateClock()
    }
    private val pkgReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) = reloadApps()
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        hideSystemBars()

        clockView = findViewById(R.id.clock)
        dateView = findViewById(R.id.date)
        grid = findViewById(R.id.grid)
        dock = findViewById(R.id.dock)
        dockHint = findViewById(R.id.dockHint)

        loadPinned()

        gridAdapter = AppsAdapter(R.layout.item_app, onClick = ::launch, onLongClick = ::togglePin)
        dockAdapter = AppsAdapter(R.layout.item_rail, onClick = ::launch, onLongClick = ::togglePin)

        grid.layoutManager = GridLayoutManager(this, computeSpan())
        grid.adapter = gridAdapter
        grid.setHasFixedSize(true)

        dock.layoutManager = LinearLayoutManager(this)
        dock.adapter = dockAdapter

        updateClock()
        reloadApps()
    }

    override fun onResume() {
        super.onResume()
        registerReceiver(clockReceiver, IntentFilter(Intent.ACTION_TIME_TICK).apply {
            addAction(Intent.ACTION_TIME_CHANGED)
            addAction(Intent.ACTION_TIMEZONE_CHANGED)
        })
        val pkgFilter = IntentFilter(Intent.ACTION_PACKAGE_ADDED).apply {
            addAction(Intent.ACTION_PACKAGE_REMOVED)
            addAction(Intent.ACTION_PACKAGE_REPLACED)
            addDataScheme("package")
        }
        registerReceiver(pkgReceiver, pkgFilter)
        updateClock()
        hideSystemBars()
    }

    override fun onPause() {
        super.onPause()
        runCatching { unregisterReceiver(clockReceiver) }
        runCatching { unregisterReceiver(pkgReceiver) }
    }

    override fun onDestroy() {
        super.onDestroy()
        io.shutdownNow()
    }

    /** HOME батырмасы — біз лаунчер болғандықтан, ешнәрсе етпейміз (осы экранда қаламыз). */
    override fun onNewIntent(intent: Intent?) {
        super.onNewIntent(intent)
        hideSystemBars()
    }

    /** Басты экраннан «артқа» шықпаймыз. */
    @Suppress("DEPRECATION")
    override fun onBackPressed() { /* no-op */ }

    // ---------------- Қолданбаларды жүктеу ----------------

    private fun reloadApps() {
        io.execute {
            val pm = packageManager
            val intent = Intent(Intent.ACTION_MAIN, null).addCategory(Intent.CATEGORY_LAUNCHER)
            val resolved = pm.queryIntentActivities(intent, 0)
            val me = packageName
            val list = resolved.asSequence()
                .mapNotNull { ri ->
                    val ai = ri.activityInfo ?: return@mapNotNull null
                    if (ai.packageName == me) return@mapNotNull null
                    runCatching {
                        AppInfo(
                            packageName = ai.packageName,
                            activityName = ai.name,
                            label = ri.loadLabel(pm).toString(),
                            icon = ri.loadIcon(pm)
                        )
                    }.getOrNull()
                }
                .distinctBy { it.packageName }
                .sortedBy { it.label.lowercase(Locale.getDefault()) }
                .toList()

            main.post {
                allApps = list
                gridAdapter.submit(list)
                refreshDock()
            }
        }
    }

    private fun refreshDock() {
        val byPkg = allApps.associateBy { it.packageName }
        val items = pinned.mapNotNull { byPkg[it] }
        dockAdapter.submit(items)
        dockHint.visibility = if (items.isEmpty()) View.VISIBLE else View.GONE
    }

    // ---------------- Әрекеттер ----------------

    private fun launch(app: AppInfo) {
        val intent = packageManager.getLaunchIntentForPackage(app.packageName)
            ?: Intent().setClassName(app.packageName, app.activityName)
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        runCatching { startActivity(intent) }.onFailure {
            Toast.makeText(this, app.label, Toast.LENGTH_SHORT).show()
        }
    }

    private fun togglePin(app: AppInfo) {
        if (pinned.contains(app.packageName)) {
            pinned.remove(app.packageName)
            Toast.makeText(this, "➖ ${app.label}", Toast.LENGTH_SHORT).show()
        } else {
            pinned.add(app.packageName)
            Toast.makeText(this, "📌 ${app.label}", Toast.LENGTH_SHORT).show()
        }
        savePinned()
        refreshDock()
    }

    // ---------------- Сағат ----------------

    private fun updateClock() {
        val now = Date()
        clockView.text = timeFmt.format(now)
        dateView.text = dateFmt.format(now).replaceFirstChar { it.uppercase() }
    }

    // ---------------- Бекітілгендерді сақтау ----------------

    private fun prefs() = getSharedPreferences("qala_launcher", Context.MODE_PRIVATE)

    private fun loadPinned() {
        val p = prefs()
        if (!p.contains("pinned")) {
            // Алғашқы іске қосуда QALA қолданбасын бекітіп қоямыз (бар болса).
            pinned.add("kz.qala.app")
            savePinned()
        } else {
            val saved = p.getString("pinned", "") ?: ""
            saved.split("\n").filter { it.isNotBlank() }.forEach { pinned.add(it) }
        }
    }

    private fun savePinned() {
        prefs().edit().putString("pinned", pinned.joinToString("\n")).apply()
    }

    // ---------------- Экран өлшемі / жүйелік жолақтар ----------------

    private fun computeSpan(): Int {
        val dm = resources.displayMetrics
        val widthDp = dm.widthPixels / dm.density
        val gridDp = widthDp - 248f // сол жақ нав-рейл
        val span = (gridDp / 120f).toInt() // ~120dp бір ұяшық
        return span.coerceIn(3, 8)
    }

    @Suppress("DEPRECATION")
    private fun hideSystemBars() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            window.setDecorFitsSystemWindows(false)
            window.insetsController?.let {
                it.hide(WindowInsets.Type.statusBars() or WindowInsets.Type.navigationBars())
                it.systemBarsBehavior = WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
            }
        } else {
            window.decorView.systemUiVisibility = (
                View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                or View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                or View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                or View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                or View.SYSTEM_UI_FLAG_FULLSCREEN
                or View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                )
        }
    }

    /** Жүйе параметрлерінен «әдепкі басты экранды» таңдату (қажет болса шақырылады). */
    @Suppress("unused")
    private fun openHomeSettings() {
        runCatching {
            startActivity(Intent(Settings.ACTION_HOME_SETTINGS))
        }.onFailure {
            runCatching {
                startActivity(Intent(Settings.ACTION_SETTINGS).setData(Uri.parse("package:$packageName")))
            }
        }
    }
}

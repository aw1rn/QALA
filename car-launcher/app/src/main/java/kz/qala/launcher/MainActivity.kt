package kz.qala.launcher

import android.app.Activity
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.graphics.Bitmap
import android.media.MediaMetadata
import android.media.session.MediaController
import android.media.session.PlaybackState
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.Settings
import android.view.View
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.recyclerview.widget.GridLayoutManager
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import com.google.android.gms.common.ConnectionResult
import com.google.android.gms.common.GoogleApiAvailability
import com.google.android.gms.maps.CameraUpdateFactory
import com.google.android.gms.maps.GoogleMap
import com.google.android.gms.maps.MapView
import com.google.android.gms.maps.model.BitmapDescriptorFactory
import com.google.android.gms.maps.model.LatLng
import com.google.android.gms.maps.model.MapStyleOptions
import com.google.android.gms.maps.model.MarkerOptions
import com.google.android.gms.maps.model.PolylineOptions
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.Executors

class MainActivity : Activity() {

    // Статус / тор
    private lateinit var clockView: TextView
    private lateinit var dateView: TextView
    private lateinit var screenTitle: TextView
    private lateinit var toggleBtn: TextView
    private lateinit var dashboard: View
    private lateinit var grid: RecyclerView
    private lateinit var dock: RecyclerView
    private lateinit var dockHint: TextView
    private lateinit var quickTop: RecyclerView
    private lateinit var quickBottom: RecyclerView
    private lateinit var navCard: View
    private lateinit var mapView: MapView
    private lateinit var mapFallback: ImageView

    // Плеер
    private lateinit var npPlaying: View
    private lateinit var npEmpty: View
    private lateinit var npArt: ImageView
    private lateinit var npTitle: TextView
    private lateinit var npArtist: TextView
    private lateinit var npPos: TextView
    private lateinit var npDur: TextView
    private lateinit var npProgress: ProgressBar
    private lateinit var npPrev: ImageView
    private lateinit var npPlay: ImageView
    private lateinit var npNext: ImageView
    private lateinit var npHint: TextView
    private lateinit var npGrant: TextView

    private lateinit var gridAdapter: AppsAdapter
    private lateinit var dockAdapter: AppsAdapter
    private lateinit var quickTopAdapter: AppsAdapter
    private lateinit var quickBottomAdapter: AppsAdapter

    private val io = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())

    private var allApps: List<AppInfo> = emptyList()
    private val pinned = LinkedHashSet<String>()
    private var showingGrid = false

    private var controller: MediaController? = null

    private val timeFmt by lazy { SimpleDateFormat("HH:mm", Locale.getDefault()) }
    private val dateFmt by lazy { SimpleDateFormat("EEE, d MMM", Locale("kk")) }

    private val clockReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) = updateClock()
    }
    private val pkgReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) = reloadApps()
    }

    private val mediaCb = object : MediaController.Callback() {
        override fun onMetadataChanged(metadata: MediaMetadata?) = updateMediaUI()
        override fun onPlaybackStateChanged(state: PlaybackState?) = updateMediaUI()
        override fun onSessionDestroyed() { controller = null; refreshMedia() }
    }

    private val ticker = object : Runnable {
        override fun run() {
            updateProgress()
            main.postDelayed(this, 500)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        hideSystemBars()

        clockView = findViewById(R.id.clock)
        dateView = findViewById(R.id.date)
        screenTitle = findViewById(R.id.screenTitle)
        toggleBtn = findViewById(R.id.toggleBtn)
        dashboard = findViewById(R.id.dashboard)
        grid = findViewById(R.id.grid)
        dock = findViewById(R.id.dock)
        dockHint = findViewById(R.id.dockHint)
        quickTop = findViewById(R.id.quickTop)
        quickBottom = findViewById(R.id.quickBottom)
        navCard = findViewById(R.id.navCard)
        mapView = findViewById(R.id.map)
        mapFallback = findViewById(R.id.mapFallback)
        setupMap(savedInstanceState)

        npPlaying = findViewById(R.id.npPlaying)
        npEmpty = findViewById(R.id.npEmpty)
        npArt = findViewById(R.id.npArt)
        npTitle = findViewById(R.id.npTitle)
        npArtist = findViewById(R.id.npArtist)
        npPos = findViewById(R.id.npPos)
        npDur = findViewById(R.id.npDur)
        npProgress = findViewById(R.id.npProgress)
        npPrev = findViewById(R.id.npPrev)
        npPlay = findViewById(R.id.npPlay)
        npNext = findViewById(R.id.npNext)
        npHint = findViewById(R.id.npHint)
        npGrant = findViewById(R.id.npGrant)

        loadPinned()

        gridAdapter = AppsAdapter(R.layout.item_app, ::launch, ::togglePin)
        dockAdapter = AppsAdapter(R.layout.item_rail, ::launch, ::togglePin)
        quickTopAdapter = AppsAdapter(R.layout.item_quick, ::launch, ::togglePin)
        quickBottomAdapter = AppsAdapter(R.layout.item_quick, ::launch, ::togglePin)

        grid.layoutManager = GridLayoutManager(this, computeSpan())
        grid.adapter = gridAdapter
        grid.setHasFixedSize(true)
        dock.layoutManager = LinearLayoutManager(this)
        dock.adapter = dockAdapter
        quickTop.layoutManager = LinearLayoutManager(this, LinearLayoutManager.HORIZONTAL, false)
        quickTop.adapter = quickTopAdapter
        quickBottom.layoutManager = LinearLayoutManager(this, LinearLayoutManager.HORIZONTAL, false)
        quickBottom.adapter = quickBottomAdapter

        toggleBtn.setOnClickListener { toggleView() }
        navCard.setOnClickListener { openNavigation() }
        npPrev.setOnClickListener { controller?.transportControls?.skipToPrevious() }
        npNext.setOnClickListener { controller?.transportControls?.skipToNext() }
        npPlay.setOnClickListener { togglePlay() }
        npGrant.setOnClickListener { openNotificationAccess() }

        updateClock()
        reloadApps()
    }

    override fun onResume() {
        super.onResume()
        registerReceiver(clockReceiver, IntentFilter(Intent.ACTION_TIME_TICK).apply {
            addAction(Intent.ACTION_TIME_CHANGED)
            addAction(Intent.ACTION_TIMEZONE_CHANGED)
        })
        registerReceiver(pkgReceiver, IntentFilter(Intent.ACTION_PACKAGE_ADDED).apply {
            addAction(Intent.ACTION_PACKAGE_REMOVED)
            addAction(Intent.ACTION_PACKAGE_REPLACED)
            addDataScheme("package")
        })
        updateClock()
        hideSystemBars()
        refreshMedia()
        main.postDelayed(ticker, 500)
        if (mapReady) runCatching { mapView.onResume() }
    }

    override fun onStart() {
        super.onStart()
        if (mapReady) runCatching { mapView.onStart() }
    }

    override fun onStop() {
        super.onStop()
        if (mapReady) runCatching { mapView.onStop() }
    }

    override fun onPause() {
        super.onPause()
        runCatching { unregisterReceiver(clockReceiver) }
        runCatching { unregisterReceiver(pkgReceiver) }
        main.removeCallbacks(ticker)
        runCatching { controller?.unregisterCallback(mediaCb) }
        if (mapReady) runCatching { mapView.onPause() }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        if (mapReady) {
            val b = Bundle()
            runCatching { mapView.onSaveInstanceState(b) }
            outState.putBundle("mapState", b)
        }
    }

    override fun onLowMemory() {
        super.onLowMemory()
        if (mapReady) runCatching { mapView.onLowMemory() }
    }

    override fun onDestroy() {
        super.onDestroy()
        io.shutdownNow()
        if (mapReady) runCatching { mapView.onDestroy() }
    }

    override fun onNewIntent(intent: Intent?) {
        super.onNewIntent(intent)
        if (showingGrid) toggleView()
        hideSystemBars()
    }

    @Suppress("DEPRECATION")
    override fun onBackPressed() {
        if (showingGrid) toggleView()
    }

    // ---------------- Дэшборд ↔ тор ----------------

    private fun toggleView() {
        showingGrid = !showingGrid
        dashboard.visibility = if (showingGrid) View.GONE else View.VISIBLE
        grid.visibility = if (showingGrid) View.VISIBLE else View.GONE
        screenTitle.setText(if (showingGrid) R.string.all_apps else R.string.app_name)
        toggleBtn.setText(if (showingGrid) R.string.back_home else R.string.show_all)
    }

    // ---------------- Қолданбаларды жүктеу ----------------

    private fun reloadApps() {
        io.execute {
            val pm = packageManager
            val intent = Intent(Intent.ACTION_MAIN, null).addCategory(Intent.CATEGORY_LAUNCHER)
            val me = packageName
            val list = pm.queryIntentActivities(intent, 0).asSequence()
                .mapNotNull { ri ->
                    val ai = ri.activityInfo ?: return@mapNotNull null
                    if (ai.packageName == me) return@mapNotNull null
                    runCatching {
                        AppInfo(ai.packageName, ai.name, ri.loadLabel(pm).toString(), ri.loadIcon(pm))
                    }.getOrNull()
                }
                .distinctBy { it.packageName }
                .sortedBy { it.label.lowercase(Locale.getDefault()) }
                .toList()

            main.post {
                allApps = list
                gridAdapter.submit(list)
                quickTopAdapter.submit(list.take(3))
                quickBottomAdapter.submit(list.drop(3).take(3))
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

    // ---------------- Тірі Google картасы (Lite Mode) ----------------

    private fun setupMap(savedInstanceState: Bundle?) {
        // Google Play Services жоқ құрылғыларда (кейбір көлік head unit) безендірілген фонға көшеміз
        val available = runCatching {
            GoogleApiAvailability.getInstance().isGooglePlayServicesAvailable(this)
        }.getOrDefault(ConnectionResult.SERVICE_MISSING)
        if (available != ConnectionResult.SUCCESS) {
            mapView.visibility = View.GONE
            mapFallback.visibility = View.VISIBLE
            return
        }
        runCatching {
            mapView.onCreate(savedInstanceState?.getBundle("mapState"))
            mapView.getMapAsync { configureMap(it) }
        }.onFailure {
            mapView.visibility = View.GONE
            mapFallback.visibility = View.VISIBLE
        }
    }

    private fun configureMap(gmap: GoogleMap) {
        runCatching {
            gmap.mapType = GoogleMap.MAP_TYPE_NORMAL
            gmap.setMapStyle(MapStyleOptions.loadRawResourceStyle(this, R.raw.map_style_dark))
            gmap.uiSettings.apply {
                isMapToolbarEnabled = false
                setAllGesturesEnabled(false)
            }
            val astana = LatLng(51.1605, 71.4704)
            val baiterek = LatLng(51.1283, 71.4305)
            gmap.moveCamera(CameraUpdateFactory.newLatLngZoom(astana, 12.8f))
            gmap.addPolyline(
                PolylineOptions().add(astana, baiterek).color(0xFF2DD4FF.toInt()).width(14f)
            )
            gmap.addMarker(
                MarkerOptions().position(baiterek)
                    .icon(BitmapDescriptorFactory.defaultMarker(BitmapDescriptorFactory.HUE_ORANGE))
            )
            gmap.setOnMapClickListener { openNavigation() }
        }
    }

    private val mapReady get() = ::mapView.isInitialized && mapView.visibility == View.VISIBLE

    private fun openNavigation() {
        // Астана ортасы — пайдаланушының навигация қолданбасын ашады
        val uri = Uri.parse("geo:51.1282,71.4306?q=51.1282,71.4306(Астана)")
        runCatching { startActivity(Intent(Intent.ACTION_VIEW, uri).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) }
            .onFailure { Toast.makeText(this, R.string.nav_title, Toast.LENGTH_SHORT).show() }
    }

    // ---------------- Музыка плеері ----------------

    private fun refreshMedia() {
        runCatching { controller?.unregisterCallback(mediaCb) }
        if (!MediaHub.hasAccess(this)) {
            controller = null
            showMediaEmpty(grant = true)
            return
        }
        controller = MediaHub.activeController(this)
        controller?.registerCallback(mediaCb, main)
        updateMediaUI()
    }

    private fun showMediaEmpty(grant: Boolean) {
        npPlaying.visibility = View.GONE
        npEmpty.visibility = View.VISIBLE
        npGrant.visibility = if (grant) View.VISIBLE else View.GONE
        npHint.setText(if (grant) R.string.np_grant else R.string.np_idle)
    }

    private fun updateMediaUI() {
        val c = controller
        val meta = c?.metadata
        if (c == null || meta == null) { showMediaEmpty(grant = false); return }

        npEmpty.visibility = View.GONE
        npPlaying.visibility = View.VISIBLE

        npTitle.text = meta.getString(MediaMetadata.METADATA_KEY_TITLE) ?: ""
        npArtist.text = meta.getString(MediaMetadata.METADATA_KEY_ARTIST)
            ?: meta.getString(MediaMetadata.METADATA_KEY_ALBUM_ARTIST) ?: ""

        val art: Bitmap? = meta.getBitmap(MediaMetadata.METADATA_KEY_ALBUM_ART)
            ?: meta.getBitmap(MediaMetadata.METADATA_KEY_ART)
            ?: meta.getBitmap(MediaMetadata.METADATA_KEY_DISPLAY_ICON)
        if (art != null) npArt.setImageBitmap(art) else npArt.setImageResource(R.drawable.ic_music)

        val playing = c.playbackState?.state == PlaybackState.STATE_PLAYING
        npPlay.setImageResource(if (playing) R.drawable.ic_pause else R.drawable.ic_play)

        updateProgress()
    }

    private fun updateProgress() {
        val c = controller ?: return
        val meta = c.metadata ?: return
        val state = c.playbackState ?: return
        val dur = meta.getLong(MediaMetadata.METADATA_KEY_DURATION)
        val pos = if (state.state == PlaybackState.STATE_PLAYING) {
            state.position + ((SystemClock.elapsedRealtime() - state.lastPositionUpdateTime) * state.playbackSpeed).toLong()
        } else state.position
        npPos.text = fmtMs(pos)
        npDur.text = fmtMs(dur)
        npProgress.progress = if (dur > 0) ((pos.coerceIn(0, dur)) * 1000 / dur).toInt() else 0
    }

    private fun togglePlay() {
        val c = controller ?: return
        if (c.playbackState?.state == PlaybackState.STATE_PLAYING) c.transportControls.pause()
        else c.transportControls.play()
    }

    private fun openNotificationAccess() {
        runCatching { startActivity(Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS)) }
            .onFailure { runCatching { startActivity(Intent(Settings.ACTION_SETTINGS)) } }
    }

    private fun fmtMs(ms: Long): String {
        if (ms <= 0) return "0:00"
        val s = ms / 1000
        return "%d:%02d".format(s / 60, s % 60)
    }

    // ---------------- Сағат ----------------

    private fun updateClock() {
        val now = Date()
        clockView.text = timeFmt.format(now)
        dateView.text = dateFmt.format(now).replaceFirstChar { it.uppercase() }
    }

    // ---------------- Бекітілгендер ----------------

    private fun prefs() = getSharedPreferences("qala_launcher", Context.MODE_PRIVATE)

    private fun loadPinned() {
        val p = prefs()
        if (!p.contains("pinned")) {
            pinned.add("kz.qala.app")
            savePinned()
        } else {
            (p.getString("pinned", "") ?: "").split("\n").filter { it.isNotBlank() }.forEach { pinned.add(it) }
        }
    }

    private fun savePinned() {
        prefs().edit().putString("pinned", pinned.joinToString("\n")).apply()
    }

    // ---------------- Экран / жүйелік жолақтар ----------------

    private fun computeSpan(): Int {
        val dm = resources.displayMetrics
        val widthDp = dm.widthPixels / dm.density
        val span = ((widthDp - 230f) / 120f).toInt()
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
}

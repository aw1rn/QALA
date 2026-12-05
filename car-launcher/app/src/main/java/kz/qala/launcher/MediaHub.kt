package kz.qala.launcher

import android.content.ComponentName
import android.content.Context
import android.media.session.MediaController
import android.media.session.MediaSessionManager
import android.provider.Settings

/**
 * Белсенді медиа-сессияны (қазір ойнап жатқан плеер) табу мен басқаруға
 * арналған жұқа көмекші. «Хабарландыруға қолжетімділік» рұқсатын талап етеді.
 */
object MediaHub {

    /** Пайдаланушы бұл қолданбаға хабарландыру тыңдаушы рұқсатын берген бе? */
    fun hasAccess(ctx: Context): Boolean {
        val enabled = Settings.Secure.getString(
            ctx.contentResolver, "enabled_notification_listeners"
        ) ?: return false
        val me = ctx.packageName
        return enabled.split(":").any { it.contains(me) }
    }

    /** Белсенді контроллерлердің біріншісін (басым плеер) қайтарады. */
    fun activeController(ctx: Context): MediaController? {
        return try {
            val msm = ctx.getSystemService(Context.MEDIA_SESSION_SERVICE) as MediaSessionManager
            val comp = ComponentName(ctx, NowPlayingService::class.java)
            msm.getActiveSessions(comp).firstOrNull()
        } catch (e: SecurityException) {
            null
        } catch (e: Exception) {
            null
        }
    }
}

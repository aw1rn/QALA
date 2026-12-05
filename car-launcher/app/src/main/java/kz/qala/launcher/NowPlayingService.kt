package kz.qala.launcher

import android.service.notification.NotificationListenerService

/**
 * Бос NotificationListenerService — тек «Хабарландыруға қолжетімділік» рұқсаты
 * арқылы MediaSessionManager-ге белсенді медиа-сессияларды оқуға жол ашу үшін
 * қажет. Хабарландыруларды өзі өңдемейді.
 */
class NowPlayingService : NotificationListenerService()

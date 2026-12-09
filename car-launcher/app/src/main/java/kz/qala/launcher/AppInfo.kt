package kz.qala.launcher

import android.graphics.drawable.Drawable

/** Бір орнатылған қолданба туралы минимум дерек. */
data class AppInfo(
    val packageName: String,
    val activityName: String,
    val label: String,
    val icon: Drawable
)

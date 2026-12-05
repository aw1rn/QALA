package kz.qala.launcher

import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.ImageView
import android.widget.TextView
import androidx.recyclerview.widget.RecyclerView

/**
 * Қолданбалар торын да (compact=false), сол жақ dock-ты да (compact=true)
 * бір адаптер арқылы көрсетеміз — артық класс жоқ, RAM аз.
 */
class AppsAdapter(
    private val compact: Boolean,
    private val onClick: (AppInfo) -> Unit,
    private val onLongClick: (AppInfo) -> Unit
) : RecyclerView.Adapter<AppsAdapter.VH>() {

    private val items = ArrayList<AppInfo>()

    fun submit(list: List<AppInfo>) {
        items.clear()
        items.addAll(list)
        notifyDataSetChanged()
    }

    class VH(view: View) : RecyclerView.ViewHolder(view) {
        val tile: View = view.findViewById(R.id.tile)
        val icon: ImageView = view.findViewById(R.id.icon)
        val label: TextView? = view.findViewById(R.id.label)
    }

    override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): VH {
        val layout = if (compact) R.layout.item_dock else R.layout.item_app
        val v = LayoutInflater.from(parent.context).inflate(layout, parent, false)
        return VH(v)
    }

    override fun onBindViewHolder(holder: VH, position: Int) {
        val app = items[position]
        holder.icon.setImageDrawable(app.icon)
        holder.label?.text = app.label
        holder.tile.setOnClickListener { onClick(app) }
        holder.tile.setOnLongClickListener { onLongClick(app); true }
    }

    override fun getItemCount(): Int = items.size
}

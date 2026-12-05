package kz.qala.launcher

import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.ImageView
import android.widget.TextView
import androidx.recyclerview.widget.RecyclerView

/**
 * Бір адаптер — кез келген жол/плитка макетімен (layoutRes).
 *  • тор үшін  → R.layout.item_app  (тік: плитка + белгі)
 *  • рейл үшін → R.layout.item_rail (көлденең: шағын плитка + белгі)
 */
class AppsAdapter(
    private val layoutRes: Int,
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
        val hit: View = view.findViewById(R.id.hit)
        val icon: ImageView = view.findViewById(R.id.icon)
        val label: TextView? = view.findViewById(R.id.label)
    }

    override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): VH {
        val v = LayoutInflater.from(parent.context).inflate(layoutRes, parent, false)
        return VH(v)
    }

    override fun onBindViewHolder(holder: VH, position: Int) {
        val app = items[position]
        holder.icon.setImageDrawable(app.icon)
        holder.label?.text = app.label
        holder.hit.setOnClickListener { onClick(app) }
        holder.hit.setOnLongClickListener { onLongClick(app); true }
    }

    override fun getItemCount(): Int = items.size
}

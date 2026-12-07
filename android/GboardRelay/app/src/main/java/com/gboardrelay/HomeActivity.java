package com.gboardrelay;

import android.app.Activity;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ResolveInfo;
import android.graphics.Color;
import android.graphics.drawable.ColorDrawable;
import android.graphics.drawable.Drawable;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.provider.Settings;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.widget.AbsListView;
import android.widget.BaseAdapter;
import android.widget.GridView;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;

import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/**
 * A bare home screen: dark background, a grid of the launchable apps, nothing else.
 * Tap opens an app, long press opens its app info. No widgets, no search bar, no
 * wallpaper. It is a stand-in for a full launcher so the device does not need one
 * running (or drawing its own search bar) as HOME.
 *
 * Shipped disabled in the manifest: enable it and pick it as the home app by hand
 * (see the comment on the activity entry).
 */
public class HomeActivity extends Activity {

    private static final int BG = 0xFF121212;
    private static final int FG = 0xFFE0E0E0;

    private static final class Entry {
        final String key;          // component flattened, also the icon cache key
        final ComponentName name;
        final String label;
        Drawable icon;
        Entry(ComponentName n, String label, Drawable icon) {
            this.name = n;
            this.key = n.flattenToShortString();
            this.label = label;
            this.icon = icon;
        }
    }

    private final Handler main = new Handler(Looper.getMainLooper());
    private List<Entry> entries = new ArrayList<>();
    private GridAdapter adapter;
    private GridView grid;
    private int tile;           // icon edge in px
    private int pad;
    private boolean loading;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        float d = getResources().getDisplayMetrics().density;
        tile = Math.round(48 * d);
        pad = Math.round(8 * d);

        getWindow().setBackgroundDrawable(new ColorDrawable(BG));
        getWindow().setStatusBarColor(BG);
        getWindow().setNavigationBarColor(BG);

        grid = new GridView(this);
        grid.setNumColumns(GridView.AUTO_FIT);
        grid.setColumnWidth(Math.round(84 * d));
        grid.setStretchMode(GridView.STRETCH_COLUMN_WIDTH);
        grid.setVerticalSpacing(Math.round(6 * d));
        grid.setPadding(pad, Math.round(12 * d), pad, pad);
        grid.setClipToPadding(false);
        grid.setSelector(new ColorDrawable(Color.TRANSPARENT));
        grid.setOverScrollMode(View.OVER_SCROLL_NEVER);
        adapter = new GridAdapter();
        grid.setAdapter(adapter);
        grid.setOnItemClickListener((p, v, pos, id) -> launch(entries.get(pos)));
        grid.setOnItemLongClickListener((p, v, pos, id) -> {
            appInfo(entries.get(pos));
            return true;
        });
        setContentView(grid);
    }

    @Override
    protected void onStart() {
        super.onStart();
        reload();
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        // Home pressed while already here: back to the top.
        if (grid != null) grid.setSelection(0);
    }

    @Override
    public void onBackPressed() {
        // This is home; there is nowhere to go back to.
    }

    @Override
    public void onTrimMemory(int level) {
        super.onTrimMemory(level);
        if (level >= TRIM_MEMORY_UI_HIDDEN) {
            // Icons come back with the next onStart.
            for (Entry e : entries) e.icon = null;
        }
    }

    /** Re-read the launchable apps on a worker thread; icons already loaded are reused. */
    private void reload() {
        if (loading) return;
        loading = true;
        final Context app = getApplicationContext();
        final Map<String, Drawable> known = new HashMap<>();
        for (Entry e : entries) if (e.icon != null) known.put(e.key, e.icon);
        new Thread(() -> {
            final List<Entry> fresh = query(app, known);
            main.post(() -> {
                loading = false;
                entries = fresh;
                adapter.notifyDataSetChanged();
            });
        }, "home-load").start();
    }

    private static List<Entry> query(Context c, Map<String, Drawable> known) {
        PackageManager pm = c.getPackageManager();
        Intent probe = new Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER);
        List<ResolveInfo> found = pm.queryIntentActivities(probe, 0);
        List<Entry> out = new ArrayList<>(found.size());
        for (ResolveInfo ri : found) {
            ComponentName cn = new ComponentName(ri.activityInfo.packageName, ri.activityInfo.name);
            Drawable icon = known.get(cn.flattenToShortString());
            if (icon == null) icon = ri.loadIcon(pm);
            out.add(new Entry(cn, String.valueOf(ri.loadLabel(pm)), icon));
        }
        Collections.sort(out, (a, b) -> a.label.compareToIgnoreCase(b.label));
        return out;
    }

    private void launch(Entry e) {
        Intent i = new Intent(Intent.ACTION_MAIN)
                .addCategory(Intent.CATEGORY_LAUNCHER)
                .setComponent(e.name)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_RESET_TASK_IF_NEEDED);
        try { startActivity(i); } catch (Exception ignored) {}
    }

    private void appInfo(Entry e) {
        Intent i = new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                Uri.fromParts("package", e.name.getPackageName(), null))
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        try { startActivity(i); } catch (Exception ignored) {}
    }

    private final class GridAdapter extends BaseAdapter {
        @Override public int getCount() { return entries.size(); }
        @Override public Object getItem(int p) { return entries.get(p); }
        @Override public long getItemId(int p) { return p; }

        @Override
        public View getView(int p, View convert, ViewGroup parent) {
            LinearLayout cell;
            ImageView img;
            TextView label;
            if (convert == null) {
                cell = new LinearLayout(HomeActivity.this);
                cell.setOrientation(LinearLayout.VERTICAL);
                cell.setGravity(Gravity.CENTER_HORIZONTAL);
                cell.setPadding(pad / 2, pad, pad / 2, pad);
                TypedValue tv = new TypedValue();
                if (getTheme().resolveAttribute(android.R.attr.selectableItemBackground, tv, true)) {
                    cell.setBackgroundResource(tv.resourceId);
                }
                img = new ImageView(HomeActivity.this);
                img.setLayoutParams(new LinearLayout.LayoutParams(tile, tile));
                cell.addView(img);
                label = new TextView(HomeActivity.this);
                label.setTextColor(FG);
                label.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
                label.setGravity(Gravity.CENTER_HORIZONTAL);
                label.setMaxLines(2);
                label.setEllipsize(android.text.TextUtils.TruncateAt.END);
                label.setPadding(0, pad / 2, 0, 0);
                cell.addView(label, new LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
                cell.setLayoutParams(new AbsListView.LayoutParams(
                        AbsListView.LayoutParams.MATCH_PARENT, AbsListView.LayoutParams.WRAP_CONTENT));
            } else {
                cell = (LinearLayout) convert;
                img = (ImageView) cell.getChildAt(0);
                label = (TextView) cell.getChildAt(1);
            }
            Entry e = entries.get(p);
            img.setImageDrawable(e.icon);
            label.setText(e.label);
            return cell;
        }
    }
}

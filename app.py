# app.py — Bibliothèque GPX locale (lecture d'un dossier et affichage sur carte)
# La logique métier (lecture GPX, statistiques, arborescence…) est dans gpx_core.py ;
# ce fichier ne contient que l'interface Streamlit, le rendu Folium et le mode CLI.
import os
import sys
import argparse
import tempfile
import json
import logging
import yaml
from html import escape
from typing import List, Dict, Optional

ST_AVAILABLE = False
AUTH_AVAILABLE = False
try:
    import streamlit as st
    from streamlit_folium import st_folium
    ST_AVAILABLE = True
    try:
        import streamlit_authenticator as stauth
        AUTH_AVAILABLE = True
    except Exception:
        stauth = None
except Exception:
    st = None
    st_folium = None
    stauth = None

try:
    import folium
    from folium.plugins import MarkerCluster
    import plotly.graph_objects as go
except ModuleNotFoundError:
    print("[ERREUR] Modules requis manquants (gpxpy, folium, plotly).",
          file=sys.stderr)
    raise

from gpx_core import (
    GPXLibrary,
    ElevationProfile,
    LatLon,
    build_tree,
    compute_elevation_profile,
    emoji_for_icon,
    geocode,
    write_csv,
)
from gpx_index import GPXIndex


def _fragment(func):
    """st.fragment si Streamlit est disponible (permet l'import en mode CLI)"""
    return st.fragment(func) if ST_AVAILABLE else func


# Centre par défaut : Clermont-Ferrand, France
DEFAULT_CENTER = (45.7772, 3.0870)

# ---------------------------------------------------------------------------------------------
# Rendu de la carte (Folium)
# ---------------------------------------------------------------------------------------------


class MapRenderer:
    """Gestionnaire pour la génération et l'affichage des cartes"""

    FOLDER_COLORS = ['blue', 'green', 'red', 'orange', 'purple',
                     'darkred', 'cadetblue', 'darkgreen', 'darkblue', 'pink']
    GPX_COLORS = ['blue', 'green', 'red', 'orange', 'purple',
                  'darkred', 'crimson', 'darkblue', 'darkgreen',
                  'cadetblue', 'darkpurple', 'pink', 'darkorange',
                  'lime', 'teal', 'navy', 'maroon', 'olive', 'fuchsia',
                  'chocolate', 'indigo', 'tomato', 'gold', 'violet', 'coral', 'salmon']

    # Fonds de carte proposés dans le sélecteur de couches (le premier est affiché par défaut)
    BASEMAPS = [
        {"name": "OpenStreetMap", "tiles": "OpenStreetMap", "attr": None, "max_zoom": 19},
        {"name": "OpenTopoMap (relief)",
         "tiles": "https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png",
         "attr": 'Données &copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>, '
                 'SRTM | Style &copy; <a href="https://opentopomap.org">OpenTopoMap</a> (CC-BY-SA)',
         "max_zoom": 17},
        {"name": "IGN Plan",
         "tiles": "https://data.geopf.fr/wmts?SERVICE=WMTS&REQUEST=GetTile&VERSION=1.0.0"
                  "&LAYER=GEOGRAPHICALGRIDSYSTEMS.PLANIGNV2&STYLE=normal&TILEMATRIXSET=PM"
                  "&FORMAT=image/png&TILEMATRIX={z}&TILEROW={y}&TILECOL={x}",
         "attr": '&copy; <a href="https://www.ign.fr/">IGN</a> - Géoplateforme',
         "max_zoom": 19},
        {"name": "IGN Photos aériennes",
         "tiles": "https://data.geopf.fr/wmts?SERVICE=WMTS&REQUEST=GetTile&VERSION=1.0.0"
                  "&LAYER=ORTHOIMAGERY.ORTHOPHOTOS&STYLE=normal&TILEMATRIXSET=PM"
                  "&FORMAT=image/jpeg&TILEMATRIX={z}&TILEROW={y}&TILECOL={x}",
         "attr": '&copy; <a href="https://www.ign.fr/">IGN</a> - Géoplateforme',
         "max_zoom": 19},
        {"name": "CyclOSM (vélo)",
         "tiles": "https://{s}.tile-cyclosm.openstreetmap.fr/cyclosm/{z}/{x}/{y}.png",
         "attr": '<a href="https://www.cyclosm.org">CyclOSM</a> | Données &copy; '
                 '<a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
         "max_zoom": 20},
        {"name": "Satellite (Esri)",
         "tiles": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
         "attr": "Tiles &copy; Esri &mdash; Source: Esri, Maxar, Earthstar Geographics, and the GIS User Community",
         "max_zoom": 19},
    ]

    def __init__(self, library: GPXLibrary):
        self.library = library

    def _color_map(self, color_per_gpx: bool) -> Dict[str, str]:
        """Une couleur par fichier GPX ou par dossier"""
        items = self.library.tracks + self.library.routes + self.library.waypoints
        if color_per_gpx:
            keys, palette = {i.file_path for i in items}, self.GPX_COLORS
        else:
            keys, palette = {i.folder_path for i in items}, self.FOLDER_COLORS
        return {key: palette[i % len(palette)] for i, key in enumerate(sorted(keys))}

    def _create_base_map(self, center: LatLon, zoom: int) -> folium.Map:
        """Crée la carte Folium avec tous les fonds de carte disponibles"""
        m = folium.Map(location=center, zoom_start=zoom, tiles=None)
        for i, basemap in enumerate(self.BASEMAPS):
            folium.TileLayer(
                tiles=basemap["tiles"],
                attr=basemap["attr"],
                name=basemap["name"],
                max_zoom=basemap["max_zoom"],
                overlay=False,
                control=True,
                show=(i == 0),
            ).add_to(m)
        return m

    def create_map(self, show_tracks: bool = True, show_routes: bool = True, show_wpts: bool = True,
                   center: Optional[LatLon] = None, cluster_waypoints: bool = True,
                   color_per_gpx: bool = False) -> folium.Map:
        """Crée une carte Folium avec les données GPX.

        Si center est fourni (lieu recherché), la carte y est centrée avec un zoom plus serré ;
        sinon elle est centrée sur le premier élément chargé.
        """
        if center:
            zoom = 8
        else:
            center = self.library.first_point() or DEFAULT_CENTER
            zoom = 6

        m = self._create_base_map(center, zoom)

        colors = self._color_map(color_per_gpx)

        def color_of(item) -> str:
            return colors.get(item.file_path if color_per_gpx else item.folder_path, 'blue')

        # Les textes issus des fichiers GPX sont échappés avant d'être insérés dans le HTML
        if show_tracks:
            for track in self.library.tracks:
                if not track.geometry:
                    continue
                popup_text = (f"<b>Trace:</b> {escape(track.name)}"
                              f"<br><b>Dossier:</b> {escape(os.path.basename(track.folder_path))}")
                if track.description:
                    popup_text += f"<br><i>{escape(track.description)}</i>"
                folium.PolyLine(track.geometry, color=color_of(track), weight=3,
                                popup=folium.Popup(popup_text, max_width=300)).add_to(m)

        if show_routes:
            for route in self.library.routes:
                if not route.geometry:
                    continue
                popup_text = (f"<b>Route:</b> {escape(route.name)}"
                              f"<br><b>Dossier:</b> {escape(os.path.basename(route.folder_path))}")
                folium.PolyLine(route.geometry, color=color_of(route), weight=2, dash_array='5',
                                popup=folium.Popup(popup_text, max_width=300)).add_to(m)

        if show_wpts:
            if cluster_waypoints:
                marker_parent = MarkerCluster(
                    max_cluster_radius=50,            # Rayon maximum pour l'agrégation (px)
                    disable_clustering_at_zoom=10,    # Zoom à partir duquel on n'agrège plus
                    spiderfy_on_max_zoom=True,        # Séparer les marqueurs au zoom max
                    show_coverage_on_hover=False,
                    zoom_to_bounds_on_click=True,
                    control=False                     # Pas listé dans le sélecteur de couches
                ).add_to(m)
            else:
                marker_parent = m

            for wpt in self.library.waypoints:
                emoji = emoji_for_icon(wpt.icon, wpt.name)
                popup_text = f"{emoji} <b>{escape(wpt.name)}</b>"
                if wpt.description:
                    popup_text += f"<br><i>{escape(wpt.description)}</i>"
                folium.Marker(
                    [wpt.lat, wpt.lon],
                    popup=folium.Popup(popup_text, max_width=450),
                    icon=folium.DivIcon(
                        html=f'<div style="font-size: 20px; text-align: center;">{emoji}</div>',
                        icon_size=(20, 20),
                        icon_anchor=(10, 10)
                    )
                ).add_to(marker_parent)

        # Sélecteur de fond de carte (en haut à droite de la carte)
        folium.LayerControl(position='topright', collapsed=True).add_to(m)

        return m


def create_elevation_chart(profile: ElevationProfile) -> go.Figure:
    """Crée le graphique altitude/distance"""
    fig = go.Figure()
    if not profile.has_data:
        fig.add_annotation(
            text="Aucune donnée d'altitude disponible",
            xref="paper", yref="paper",
            x=0.5, y=0.5, showarrow=False,
            font=dict(size=16)
        )
        fig.update_layout(
            title="Profil altitude/distance",
            xaxis_title="Distance (km)",
            yaxis_title="Altitude (m)",
            height=300
        )
        return fig

    fig.add_trace(go.Scatter(
        x=profile.distances_km,
        y=profile.elevations,
        mode='lines',
        name='Altitude',
        line=dict(color='blue', width=2),
        fill='tonexty'
    ))
    fig.update_layout(
        title="Profil altitude/distance",
        xaxis_title="Distance (km)",
        yaxis_title="Altitude (m)",
        height=300,
        margin=dict(l=50, r=50, t=50, b=50),
        showlegend=False
    )
    return fig


# ---------------------------------------------------------------------------------------------
# Persistance locale et arborescence (interface)
# ---------------------------------------------------------------------------------------------


class DataManager:
    """Gestionnaire pour les données persistantes"""

    def __init__(self):
        self.state_file = os.path.join(
            tempfile.gettempdir(), "gpx_app_state.json")

    def load_last_folder(self) -> str:
        """Charge le dernier dossier utilisé"""
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, "r") as f:
                    state = json.load(f)
                return state.get("last_folder", os.getcwd())
            except Exception:
                return os.getcwd()
        return os.getcwd()

    def save_last_folder(self, folder: str) -> None:
        """Sauvegarde le dernier dossier utilisé"""
        try:
            with open(self.state_file, "w") as f:
                json.dump({"last_folder": folder}, f)
        except Exception:
            pass


class TreeView:
    """Affichage de l'arborescence (construite par gpx_core.build_tree) avec des cases à cocher"""

    def render_tree(self, tree: Dict, selected: List[str], depth: int = 0) -> None:
        """Affiche l'arborescence avec des cases à cocher"""
        if not ST_AVAILABLE:
            return

        indent = ' ' * (depth * 4)
        label = f"{indent}{tree['name']} ({tree.get('gpx_count', 0)})"

        # État initial basé sur la sélection actuelle
        initial = tree["path"] in selected
        checked = st.sidebar.checkbox(label, value=initial, key=tree["path"])

        # Gestion de la sélection/désélection
        if checked and tree["path"] not in selected:
            # Cocher : ajouter ce dossier et tous ses enfants
            selected.append(tree["path"])
            for child in tree.get("children", []):
                self._add_children_recursive(child, selected)
        elif not checked and tree["path"] in selected:
            # Décocher : retirer ce dossier et tous ses enfants
            selected.remove(tree["path"])
            for child in tree.get("children", []):
                self._remove_children_recursive(child, selected)

        # Rendu récursif des enfants
        for child in tree.get("children", []):
            self.render_tree(child, selected, depth=depth+1)

        # Après le rendu des enfants, vérifier si le parent doit être décoché
        # si aucun de ses enfants n'est sélectionné
        if tree.get("children") and tree["path"] in selected:
            if not self._has_any_child_selected(tree, selected):
                selected.remove(tree["path"])

    def _has_any_child_selected(self, tree: Dict, selected: List[str]) -> bool:
        """Vérifie si au moins un descendant est sélectionné"""
        for child in tree.get("children", []):
            if child["path"] in selected or self._has_any_child_selected(child, selected):
                return True
        return False

    def _add_children_recursive(self, child: Dict, selected: List[str]) -> None:
        """Ajoute récursivement tous les enfants à la sélection"""
        if child["path"] not in selected:
            selected.append(child["path"])
        for grandchild in child.get("children", []):
            self._add_children_recursive(grandchild, selected)

    def _remove_children_recursive(self, child: Dict, selected: List[str]) -> None:
        """Retire récursivement tous les enfants de la sélection"""
        if child["path"] in selected:
            selected.remove(child["path"])
        for grandchild in child.get("children", []):
            self._remove_children_recursive(grandchild, selected)


# ---------------------------------------------------------------------------------------------
# Application principale
# ---------------------------------------------------------------------------------------------


class GPXApp:
    """Application principale pour la visualisation GPX"""

    def __init__(self):
        self.library = GPXLibrary()
        self.map_renderer = MapRenderer(self.library)
        self.data_manager = DataManager()
        self.tree_view = TreeView()

    def _check_authentication_state(self) -> None:
        """Vérifie l'état d'authentification sans afficher le formulaire"""
        if not ST_AVAILABLE or not AUTH_AVAILABLE:
            return

        default_root_folder = os.environ.get("GPX_ROOT_FOLDER")
        is_hosted_mode = default_root_folder is not None and os.path.isdir(default_root_folder)

        if not is_hosted_mode:
            return

        if st.session_state.get("authenticated", False):
            return

        if 'authentication_status' in st.session_state and st.session_state["authentication_status"]:
            st.session_state["authenticated"] = True
            if 'name' in st.session_state:
                st.session_state["name"] = st.session_state["name"]
            if 'username' in st.session_state:
                st.session_state["username"] = st.session_state["username"]
            if "tree" in st.session_state:
                del st.session_state["tree"]
            if "tree_root" in st.session_state:
                del st.session_state["tree_root"]
            st.rerun()

    def _render_login_in_sidebar(self) -> None:
        """Affiche le formulaire de login dans la sidebar"""
        default_root_folder = os.environ.get("GPX_ROOT_FOLDER")
        is_hosted_mode = default_root_folder is not None and os.path.isdir(default_root_folder)

        if not is_hosted_mode or not AUTH_AVAILABLE:
            return

        if st.session_state.get("authenticated", False):
            return

        config_file = os.environ.get("GPX_AUTH_CONFIG", "config.yaml")

        if not os.path.exists(config_file):
            return

        # Utiliser un expander pour le login (volet déroulant)
        # Le formulaire sera créé dans l'expander
        try:
            with open(config_file, 'r') as file:
                config = yaml.load(file, Loader=yaml.SafeLoader)

            authenticator = stauth.Authenticate(
                config['credentials'],
                config['cookie']['name'],
                config['cookie']['key'],
                config['cookie']['expiry_days']
            )

            # Créer l'expander et mettre le login dedans
            with st.expander("🔐 Connexion", expanded=False):
                # Utiliser location='main' pour que le formulaire s'affiche dans l'expander
                authenticator.login(location='main')

                if 'authentication_status' in st.session_state:
                    if st.session_state["authentication_status"]:
                        st.session_state["authenticated"] = True
                        if 'name' in st.session_state:
                            st.session_state["name"] = st.session_state["name"]
                        if 'username' in st.session_state:
                            st.session_state["username"] = st.session_state["username"]
                        if "tree" in st.session_state:
                            del st.session_state["tree"]
                        if "tree_root" in st.session_state:
                            del st.session_state["tree_root"]
                        st.rerun()
                    elif st.session_state["authentication_status"] == False:
                        st.error('Nom d\'utilisateur ou mot de passe incorrect')
                        st.info('💡 **Important** : Utilisez le **username** (la clé dans config.yaml sous "usernames"), pas le nom complet ni l\'email.')
        except Exception as e:
            with st.expander("🔐 Connexion", expanded=False):
                st.error(f"Erreur lors de l'authentification : {e}")

    def run_cli(self, folders: List[str], map_out: str, csv_out: str,
                show_tracks: bool, show_routes: bool, show_wpts: bool) -> int:
        """Exécute l'application en mode CLI"""
        self.library.load_folders(folders)

        if self.library.is_empty():
            print("[WARN] Aucun fichier GPX trouvé.")
            return 1

        # Génération de la carte
        map_obj = self.map_renderer.create_map(
            show_tracks, show_routes, show_wpts, color_per_gpx=False)
        map_obj.save(map_out)

        # Génération du CSV
        write_csv(csv_out, self.library, show_tracks, show_routes, show_wpts)

        print(f"[INFO] Carte enregistrée dans {map_out}")
        print(f"[INFO] Récapitulatif CSV enregistré dans {csv_out}")
        return 0

    @staticmethod
    def _index_root() -> Optional[str]:
        """Dossier racine indexé : celui du mode hébergé, sinon l'arborescence chargée"""
        hosted_root = os.environ.get("GPX_ROOT_FOLDER")
        if hosted_root and os.path.isdir(hosted_root):
            return hosted_root
        return st.session_state.get("tree_root")

    def _load_selected_folders(self, folders: List[str]) -> None:
        """Charge les GPX des dossiers sélectionnés avec une barre de progression.

        L'index est d'abord mis à jour (seuls les fichiers nouveaux ou modifiés sont relus),
        puis la carte est chargée depuis l'index. En cas de problème avec l'index, les
        fichiers sont lus directement.
        """
        progress_bar = st.progress(0)
        status_text = st.empty()

        def on_progress(i: int, total: int, file_path: str) -> None:
            status_text.text(f"Lecture de {os.path.basename(file_path)} ({i + 1}/{total})...")
            progress_bar.progress(i / total if total else 1.0)

        root = self._index_root()
        try:
            if not root:
                raise ValueError("aucun dossier racine")
            with GPXIndex(root) as index:
                report = index.refresh(progress=on_progress)
                index.load_library(self.library, index.search(folders=folders))
            if report.errors:
                st.warning(f"{len(report.errors)} fichier(s) illisible(s) ignoré(s) : "
                           + ", ".join(os.path.basename(p) for p, _ in report.errors[:5]))
        except Exception as e:
            logging.getLogger(__name__).exception("Index indisponible")
            st.warning(f"Index indisponible ({e}) : lecture directe des fichiers.")
            self.library.load_folders(folders, progress=on_progress)
        progress_bar.empty()
        status_text.empty()

    @_fragment
    def _render_map_fragment(self):
        """Fragment pour l'affichage de la carte (évite les rechargements automatiques)"""
        try:
            # Le lieu recherché (s'il y en a un) sert de centre ; sinon centrage sur les traces
            map_obj = self.map_renderer.create_map(
                st.session_state.get("show_tracks", True),
                st.session_state.get("show_routes", True),
                st.session_state.get("show_wpts", True),
                center=st.session_state.get("search_center"),
                cluster_waypoints=st.session_state.get("cluster_waypoints", True),
                color_per_gpx=st.session_state.get("color_per_gpx", False))
            st.session_state["center_on_tracks"] = False

            st_folium(map_obj, width=1080, height=720)
        except Exception as e:
            st.error(f"Impossible d'afficher la carte : {e}")

    def run_streamlit_ui(self) -> None:
        """Exécute l'interface Streamlit"""
        if not ST_AVAILABLE:
            print("[ERREUR] Streamlit non disponible")
            return

        st.set_page_config(page_title="GEOCOUCOU", layout="wide")

        # Vérifier l'état d'authentification (sans afficher le login)
        self._check_authentication_state()

        # CSS pour réduire les espaces blancs
        st.markdown("""
        <style>
        .st_folium {
            margin-bottom: 0 !important;
        }
        .element-container {
            margin-bottom: 0.5rem !important;
        }
        .stMarkdown {
            margin-bottom: 0.5rem !important;
        }
        /* Réduire l'espace après la carte */
        div[data-testid="stVerticalBlock"] > div:has(.st_folium) {
            margin-bottom: 0 !important;
        }
        </style>
        """, unsafe_allow_html=True)

        # En-tête avec logo et titre - approche simple
        if os.path.exists("logo.jpg"):
            col1, col2 = st.columns([1, 6])
            with col1:
                # Taille plus grande pour réduire la pixellisation
                st.image("logo.jpg", width=100)
            with col2:
                st.markdown(
                    '<h1 style="color: rgba(65,82,174,255); margin: 0; padding: 0;">GEOCOUCOU</h1>', unsafe_allow_html=True)
        else:
            st.markdown(
                '<h1 style="color: rgba(65,82,174,255); margin: 0; padding: 0;">GEOCOUCOU</h1>', unsafe_allow_html=True)

        # CSS pour améliorer la qualité d'image
        st.markdown("""
        <style>
        .stImage > img {
            object-fit: contain;
            image-rendering: high-quality;
        }
        </style>
        """, unsafe_allow_html=True)

        # Volet gauche - Contrôles
        with st.sidebar:
            # Déterminer le mode (local ou hébergé)
            default_root_folder = os.environ.get("GPX_ROOT_FOLDER")
            is_hosted_mode = default_root_folder is not None and os.path.isdir(default_root_folder)

            # Afficher les informations utilisateur et déconnexion en mode hébergé
            if is_hosted_mode and st.session_state.get("authenticated"):
                user_name = st.session_state.get('name', st.session_state.get('username', 'Utilisateur'))
                with st.expander(f"👤 {user_name}", expanded=False):
                    st.markdown(f"**Connecté en tant que :** {user_name}")
                    config_file = os.environ.get("GPX_AUTH_CONFIG", "config.yaml")
                    if os.path.exists(config_file) and AUTH_AVAILABLE:
                        try:
                            with open(config_file, 'r') as file:
                                config = yaml.load(file, Loader=yaml.SafeLoader)
                            authenticator = stauth.Authenticate(
                                config['credentials'],
                                config['cookie']['name'],
                                config['cookie']['key'],
                                config['cookie']['expiry_days']
                            )
                            authenticator.logout('Déconnexion', 'sidebar', key='logout_button')
                        except Exception:
                            if st.button("🚪 Déconnexion", type="secondary"):
                                for key in list(st.session_state.keys()):
                                    del st.session_state[key]
                                st.rerun()
                    else:
                        if st.button("🚪 Déconnexion", type="secondary"):
                            for key in list(st.session_state.keys()):
                                del st.session_state[key]
                            st.rerun()
            elif is_hosted_mode and not st.session_state.get("authenticated", False):
                # Afficher le formulaire de login dans la sidebar si non authentifié
                self._render_login_in_sidebar()

            st.header("Contenu")

            # Configuration du dossier
            if is_hosted_mode:
                # Mode hébergé : charger automatiquement depuis la racine configurée
                # Si authentifié : accès complet, sinon : uniquement le dossier Public
                is_authenticated = st.session_state.get("authenticated", False)
                if is_authenticated:
                    root_folder = default_root_folder
                else:
                    public_folder = os.path.join(default_root_folder, "Public")
                    if os.path.isdir(public_folder):
                        root_folder = public_folder
                    else:
                        root_folder = default_root_folder

                if "tree" not in st.session_state or st.session_state.get("tree_root") != root_folder:
                    st.session_state["tree"] = build_tree(root_folder)
                    st.session_state["tree_root"] = root_folder
                    st.session_state["selected"] = []
                    if is_authenticated:
                        st.success("Arborescence complète chargée automatiquement !")
                    else:
                        st.info("📁 Affichage du dossier Public. Connectez-vous pour accéder à toute l'arborescence.")
            else:
                # Mode local : afficher le champ texte pour que l'utilisateur entre le chemin
                last_folder = self.data_manager.load_last_folder()
                root_folder = st.text_input("Dossier racine", last_folder)

                if st.button("📁 Charger l'arborescence", type="secondary"):
                    if not os.path.isdir(root_folder):
                        st.error(f"Dossier introuvable : {root_folder}")
                    else:
                        self.data_manager.save_last_folder(root_folder)
                        st.session_state["tree"] = build_tree(root_folder)
                        st.session_state["tree_root"] = root_folder
                        st.session_state["selected"] = []
                        st.success("Arborescence chargée !")

            # Arborescence des dossiers
            if "tree" in st.session_state:
                st.subheader("Arborescence")
                # Utiliser la sélection actuelle pour l'affichage
                current_selected = st.session_state.get("selected", [])
                self.tree_view.render_tree(
                    st.session_state["tree"], current_selected)

            # Formulaire pour contrôler l'affichage
            with st.form("map_controls_form"):
                st.subheader("Options d'affichage")
                show_tracks = st.checkbox("Afficher les pistes", value=True)
                show_routes = st.checkbox("Afficher les routes", value=True)
                show_wpts = st.checkbox(
                    "Afficher les points d'intérêt", value=True)

                # Option pour la coloration
                color_per_gpx = st.checkbox("Une couleur par GPX", value=False,
                                            help="Si coché, chaque fichier GPX aura sa propre couleur. Sinon, une couleur par dossier.")

                # Option pour contrôler l'agrégation des waypoints
                if show_wpts:
                    cluster_waypoints = st.checkbox(
                        "Agréger les waypoints (bulles de regroupement)",
                        value=True,
                        help="Désactivez pour voir tous les waypoints individuellement même au zoom faible"
                    )
                    st.session_state["cluster_waypoints"] = cluster_waypoints

                # Sauvegarder dans session_state pour persistance
                st.session_state["color_per_gpx"] = color_per_gpx

                # Bouton de soumission du formulaire (toujours présent)
                submitted = st.form_submit_button(
                    "🗺️ Afficher la carte", type="secondary")
                if submitted:
                    if not st.session_state.get("selected", []):
                        st.error("Veuillez sélectionner au moins un dossier.")
                    else:
                        # Sauvegarder les options d'affichage dans session_state
                        st.session_state["show_tracks"] = show_tracks
                        st.session_state["show_routes"] = show_routes
                        st.session_state["show_wpts"] = show_wpts

                        # Lire les fichiers GPX des dossiers sélectionnés
                        self._load_selected_folders(st.session_state["selected"])

                        # Sauvegarder les données dans session_state pour le bandeau
                        st.session_state["tracks_data"] = self.library.tracks
                        st.session_state["routes_data"] = self.library.routes
                        st.session_state["waypoints_data"] = self.library.waypoints

                        # Marquer qu'il faut centrer sur les traces
                        st.session_state["center_on_tracks"] = True

                        # Génération du CSV
                        write_csv("gpx_library_summary.csv", self.library,
                                  show_tracks, show_routes, show_wpts)

                        st.success("Carte et tableau générés !")
                        st.session_state["show_map"] = True

        # Zone principale - Affichage de la carte
        if st.session_state.get("show_map", False):
            # Restaurer les données GPX depuis session_state AVANT toute autre opération
            if "tracks_data" in st.session_state:
                self.library.tracks = st.session_state["tracks_data"]
            if "routes_data" in st.session_state:
                self.library.routes = st.session_state["routes_data"]
            if "waypoints_data" in st.session_state:
                self.library.waypoints = st.session_state["waypoints_data"]

            # Vérifier qu'il y a des données à afficher
            if self.library.is_empty():
                st.warning(
                    "Aucune donnée GPX à afficher. Veuillez d'abord charger l'arborescence et cliquer sur 'Afficher la carte'.")
                return

            # Recherche géographique discrète
            col1, col2 = st.columns([4, 1])

            with col1:
                search_location = st.text_input("Rechercher un lieu",
                                                placeholder="Rechercher un lieu...",
                                                key="search_input",
                                                label_visibility="collapsed")

            with col2:
                if st.button("🔍", type="secondary", help="Rechercher et centrer sur ce lieu"):
                    if search_location:
                        # Géocoder le lieu pour obtenir les coordonnées
                        coords = geocode(search_location)
                        if coords:
                            # Stocker les coordonnées pour centrer la carte
                            st.session_state["search_center"] = coords
                            st.success(f"Centré sur : {search_location}")
                            st.rerun()
                        else:
                            st.error(f"Lieu non trouvé : {search_location}")
                    else:
                        st.warning("Veuillez saisir un lieu")

            # CSS pour limiter la hauteur de l'iframe de la carte
            st.markdown("""
            <style>
            iframe[data-testid="stCustomComponentV1"] {
                height: 720px !important;
                max-height: 720px !important;
            }
            div.stElementContainer[data-stale="false"] iframe[data-testid="stCustomComponentV1"] {
                height: 720px !important;
                max-height: 720px !important;
            }
            div.stVerticalBlock[data-testid="stVerticalBlock"] {
                height: auto !important;
            }
            </style>
            """, unsafe_allow_html=True)

            # Fragment pour la carte (évite les rechargements automatiques)
            self._render_map_fragment()

            # Bandeau horizontal pour le profil d'altitude (séparé de la carte)
            st.markdown("---")
            st.markdown("### 📈 Profil d'altitude")

            # Les traces sont identifiées par leur chemin complet : deux fichiers de même
            # nom dans des dossiers différents restent distincts
            track_files = self.library.track_files()

            def track_label(file_path: str) -> str:
                if not file_path:
                    return "Sélectionner une trace GPX..."
                return f"{os.path.basename(os.path.dirname(file_path))}/{os.path.basename(file_path)}"

            # Interface de sélection du GPX
            col1, col2 = st.columns([4, 1])

            with col1:
                if track_files:
                    selected_track = st.selectbox(
                        "Trace GPX",
                        options=[""] + track_files,
                        format_func=track_label,
                        help="Choisissez une trace dans la liste des GPX chargés",
                        label_visibility="collapsed",
                    )
                    st.session_state["selected_track_for_profile"] = selected_track
                else:
                    st.info(
                        "Aucune trace GPX chargée. Chargez d'abord des dossiers.")
                    selected_track = ""

            with col2:
                # Bouton pour charger le profil
                if st.button("🔄 Charger le profil", type="secondary", disabled=not selected_track, use_container_width=True):
                    st.session_state["load_profile"] = True
                    st.session_state["profile_track_path"] = selected_track

                # Bouton pour télécharger la trace
                if selected_track and os.path.exists(selected_track):
                    with open(selected_track, 'rb') as f:
                        gpx_data = f.read()
                    st.download_button(
                        label="⬇️ Télécharger",
                        data=gpx_data,
                        file_name=os.path.basename(selected_track),
                        mime="application/gpx+xml",
                        type="secondary",
                        use_container_width=True
                    )
                else:
                    st.button("⬇️ Télécharger", disabled=True, use_container_width=True)

            # Afficher le profil seulement si demandé
            track_path = st.session_state.get("profile_track_path")
            if st.session_state.get("load_profile", False) and track_path:
                st.markdown(f"*Trace : {track_label(track_path)}*")

                if track_path in track_files:
                    try:
                        # Une seule lecture du fichier pour le graphique et les statistiques
                        profile = compute_elevation_profile(track_path)
                        st.plotly_chart(create_elevation_chart(profile), use_container_width=True)

                        if profile.has_data:
                            col1, col2, col3, col4 = st.columns(4)
                            with col1:
                                st.metric("Distance totale",
                                          f"{profile.total_distance_km:.1f} km")
                            with col2:
                                st.metric("Altitude max",
                                          f"{profile.max_elevation:.0f} m")
                            with col3:
                                st.metric("Altitude min",
                                          f"{profile.min_elevation:.0f} m")
                            with col4:
                                st.metric("Dénivelé positif",
                                          f"{profile.elevation_gain:.0f} m")

                    except Exception as e:
                        st.error(
                            f"Erreur lors de la lecture du fichier GPX : {e}")
                        st.info(
                            "Vérifiez que le fichier existe et est accessible")
                else:
                    st.error("Trace non trouvée dans les données chargées")

                # Bouton pour masquer le profil
                if st.button("❌ Masquer le profil", type="secondary"):
                    st.session_state["load_profile"] = False
                    st.rerun()


def run_streamlit_ui():
    """Fonction de compatibilité pour l'ancienne interface"""
    app = GPXApp()
    app.run_streamlit_ui()

# ---------------------------------------------------------------------------------------------
# Entrée principale
# ---------------------------------------------------------------------------------------------


def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Bibliothèque GPX locale — Mode CLI")
    p.add_argument("--folder", default=None, help="Dossier contenant les .gpx")
    p.add_argument("--map-out", default="gpx_library_map.html")
    p.add_argument("--csv-out", default="gpx_library_summary.csv")
    p.add_argument("--no-tracks", action="store_true")
    p.add_argument("--no-routes", action="store_true")
    p.add_argument("--no-wpts", action="store_true")
    p.add_argument("--test", action="store_true")
    return p.parse_args(list(argv))


if __name__ == "__main__":
    args = parse_args(sys.argv[1:])

    if args.test:
        print("[TEST] OK")
        sys.exit(0)

    app = GPXApp()

    if ST_AVAILABLE:
        app.run_streamlit_ui()
    else:
        if not args.folder:
            print("[ERREUR] Vous devez préciser --folder en mode CLI.",
                  file=sys.stderr)
            sys.exit(1)
        sys.exit(
            app.run_cli(
                folders=[args.folder],
                map_out=args.map_out,
                csv_out=args.csv_out,
                show_tracks=not args.no_tracks,
                show_routes=not args.no_routes,
                show_wpts=not args.no_wpts,
            )
        )

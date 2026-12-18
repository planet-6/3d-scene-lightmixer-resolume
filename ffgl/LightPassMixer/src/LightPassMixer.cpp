#include "LightPassMixer.h"

#include "BeatClock.h"
#include "Effects.h"

#include <OpenGL/OpenGL.h>
#include <sys/stat.h>

#include <algorithm>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <memory>
#include <vector>

using namespace lpm;

static_assert( LightPassMixer::kMaxLayers == SharedScene::kMaxLayers, "layer limits must match" );
static_assert( LightPassMixer::kMaxGroups == SharedScene::kMaxGroups, "group limits must match" );


static CFFGLPluginInfo PluginInfo(
	PluginFactory< LightPassMixer >,
	"P6LM",            // unikaten ID (4 znaki)
	"P6 LightPassMixr",// ime v Areni (FFGL dovoli najvec 16 znakov); polno ime je Planet6 LightPassMixer
	2,                // FFGL API major
	1,                // FFGL API minor
	4,                // verzija plugina major (v4: zamrznjena postavitev parametrov po funkciji)
	2,                // verzija plugina minor (v4.1: Scene Fade na mestu Spare 1; v4.2: Loop na mestu Spare 2 in Loop Sync; FFGL nima patch, ta je samo v CMake in Info.plist)
	FF_SOURCE,
	"Planet6 LightPassMixer: mixes pre-rendered Blender light passes (.lpack) live with dimmer, colour and BPM effects per light group.",
	"Planet6 LightPassMixer" );

// Celozaslonski trikotnik brez vertex bufferja (gl_VertexID), en sam izris na frame
static const char* kVertexShader = R"GLSL(#version 410 core
out vec2 vUV;
void main()
{
	vec2 p = vec2( ( gl_VertexID << 1 ) & 2, gl_VertexID & 2 );
	vUV = p;
	gl_Position = vec4( p * 2.0 - 1.0, 0.0, 1.0 );
}
)GLSL";

// Linearna vsota aktivnih passov, nato tonemap, sRGB in dither.
// uLights[i] = (gain r, gain g, gain b, indeks sloja); zanka gre samo cez prizgane passe.
// Med pretapljanjem scen (Scene Fade) se pristeje se stara scena (uPrev) z utezjo, ze vsebovano v
// uPrevLights: mesanje v linearni svetlobi, kot bi luci obeh scen svetile hkrati. Sicer je uPrevCount 0.
// Shader je sestavljen iz treh delov (glShaderSource z vec nizi = njihovo zaporedje); besedilo je enako
// kot en sam niz, deli so loceni samo zato, da 2. prehod dvoprehodnega mesanja uporabi iste funkcije izhoda.
static const char* kMixDecl = R"GLSL(#version 410 core
uniform sampler2DArray uPasses;
uniform sampler2DArray uPrev;
uniform vec4 uLights[ 64 ];
uniform vec4 uPrevLights[ 64 ];
uniform int uCount;
uniform int uPrevCount;
uniform int uSoft;
uniform float uDither;
uniform vec2 uFragOffset;// zamik viewporta hosta, ko risemo v predpomnilnik (isti dither vzorec)
in vec2 vUV;
out vec4 fragColor;
)GLSL";

// Izhod: sRGB, mehko ramo in dither si delita enoprehodni shader in 2. prehod dvoprehodnega mesanja
static const char* kOutputHelpers = R"GLSL(
vec3 srgbEncode( vec3 c )
{
	c = clamp( c, 0.0, 1.0 );
	return mix( c * 12.92, 1.055 * pow( c, vec3( 1.0 / 2.4 ) ) - 0.055, step( vec3( 0.0031308 ), c ) );
}

// Linearno do 0.8, nad tem mehko proti 1.0 (svetli deli se ne odrezejo trdo)
vec3 softShoulder( vec3 c )
{
	const float k = 0.8;
	vec3 x = max( c - k, 0.0 );
	return min( c, vec3( k ) ) + ( 1.0 - k ) * ( x / ( x + ( 1.0 - k ) ) );
}

float hash12( uvec2 p )
{
	uint h = p.x * 1664525u + p.y * 1013904223u;
	h ^= h >> 16; h *= 0x7feb352du; h ^= h >> 15; h *= 0x846ca68bu; h ^= h >> 16;
	return float( h & 0xffffu ) * ( 1.0 / 65535.0 );
}
)GLSL";

static const char* kMixMain = R"GLSL(
void main()
{
	vec3 acc = vec3( 0.0 );
	for( int i = 0; i < uCount; ++i )
	{
		vec4 L = uLights[ i ];
		acc += L.rgb * texture( uPasses, vec3( vUV, L.w ) ).rgb;
	}
	for( int i = 0; i < uPrevCount; ++i )
	{
		vec4 L = uPrevLights[ i ];
		acc += L.rgb * texture( uPrev, vec3( vUV, L.w ) ).rgb;
	}
	if( uSoft != 0 )
		acc = softShoulder( acc );
	vec3 outc = srgbEncode( acc );
	if( uDither > 0.0 )
	{
		uvec2 q = uvec2( gl_FragCoord.xy + uFragOffset );
		outc += ( hash12( q ) + hash12( q + uvec2( 7919u, 104729u ) ) - 1.0 ) * uDither;
	}
	fragColor = vec4( outc, 1.0 );
}
)GLSL";
static const char* const kFragmentShader[] = { kMixDecl, kOutputHelpers, kMixMain };

// Animiran loop (.lanim): isti izhod kot kMixMain, animirani sloji (uAnimLights) pa so DC iz paketa + ostanek iz
// atlasa dekodirane slicice (raziskava, rezultata 15 in 17; formula orodja blender/anim/lanim_preview.py):
//   p = piksel paketa (od zgoraj); v prvem pravokotniku sloja, ki vsebuje u = (p - izvor) * merilo (razsirjen za
//   1 teksel), bilinearno vzorcimo ravnini atlasa, mrtva cona na kodah (|koda - 512| <= uDeadZone -> 512),
//   YCbCr (BT.709, poln razpon) -> RGB, x emax = E; E == 0: DC, sicer peak * clamp((DC / peak)^(1/2,4) + E)^2,4;
//   razmerje odboja (ratio): + DC * vmax * (Y - 512) / 511; nato max(0, .).
// Ostali sloji (uLights) in stara scena med pretapljanjem (uPrev) kot v kMixMain. Uporablja se samo, ko je
// prizgan vsaj en animiran sloj; sicer plugin risi s kMixMain (staticna pot je nespremenjena).
static const char* kAnimDecl = R"GLSL(#version 410 core
uniform sampler2DArray uPasses;
uniform sampler2DArray uPrev;
uniform sampler2DRect uAtlasY;
uniform sampler2DRect uAtlasC;
uniform vec4 uLights[ 64 ];
uniform vec4 uPrevLights[ 64 ];
uniform vec4 uAnimLights[ 64 ];
uniform int uCount;
uniform int uPrevCount;
uniform int uAnimCount;
uniform int uSoft;
uniform float uDither;
uniform vec2 uFragOffset;
uniform vec4 uLayerCurve[ 64 ];// po indeksu sloja: emax, peak, prvi pravokotnik, stevilo
uniform vec4 uLayerRatio[ 64 ];// po indeksu sloja: vmax, prvi pravokotnik, stevilo, 0
uniform vec4 uRectBox[ 128 ];  // rx - 1, ry - 1, rx + rw + 1, ry + rh + 1 (teksli ploscice)
uniform vec4 uRectXf[ 128 ];   // izvor x, y (piksli paketa), merilo, 0
uniform vec4 uRectOff[ 128 ];  // ax - rx, ay - ry (premik v atlas), 0, 0
uniform vec2 uPackSize;
uniform float uChromaScale;    // 0,5 pri 4:2:0, 1 pri 4:4:4
uniform float uDeadZone;
in vec2 vUV;
out vec4 fragColor;
)GLSL";

static const char* kAnimMain = R"GLSL(
const float kCode = 65535.0 / 64.0;// R16 normaliziran -> 10-bit koda (vrednost v zgornjih 10 bitih)
const float KR    = 0.2126;
const float KB    = 0.0722;
const float KG    = 1.0 - KR - KB;

float deadZone( float c )
{
	return abs( c - 512.0 ) <= uDeadZone ? 512.0 : c;
}

// 1. prehod dvoprehodnega izrisa (ANIM_SUM) tece v locljivosti paketa: en fragment = en teksel (texelFetch, kot
// staticna vsota), sicer vzorcenje z linearnim filtrom pri vUV (kot kMixMain)
#ifdef ANIM_SUM
vec3 passAt( sampler2DArray t, float layer )
{
	return texelFetch( t, ivec3( ivec2( gl_FragCoord.xy ), int( layer ) ), 0 ).rgb;
}
#else
vec3 passAt( sampler2DArray t, float layer )
{
	return texture( t, vec3( vUV, layer ) ).rgb;
}
#endif

void main()
{
#ifdef ANIM_SUM
	vec2 pk  = vec2( gl_FragCoord.x, uPackSize.y - gl_FragCoord.y );
#else
	vec2 pk  = vec2( vUV.x, 1.0 - vUV.y ) * uPackSize;
#endif
	vec3 acc = vec3( 0.0 );
	for( int i = 0; i < uAnimCount; ++i )
	{
		vec4 L   = uAnimLights[ i ];
		int l    = int( L.w );
		vec3 dc  = passAt( uPasses, L.w );
		vec4 cv  = uLayerCurve[ l ];
		vec3 o   = dc;
		int r0   = int( cv.z );
		int r1   = r0 + int( cv.w );
		for( int r = r0; r < r1; ++r )
		{
			vec4 xf = uRectXf[ r ];
			vec2 u  = ( pk - xf.xy ) * xf.z;
			vec4 b  = uRectBox[ r ];
			if( all( greaterThanEqual( u, b.xy ) ) && all( lessThan( u, b.zw ) ) )
			{
				vec2 a  = u + uRectOff[ r ].xy;
				float y = deadZone( texture( uAtlasY, a ).r * kCode );
				vec2 c  = texture( uAtlasC, a * uChromaScale ).rg * kCode;
				c       = vec2( deadZone( c.x ), deadZone( c.y ) );
				if( y != 512.0 || c.x != 512.0 || c.y != 512.0 )
				{
					vec3 e  = ( vec3( y, c ) - 512.0 ) / 511.0;// Y, Cb, Cr
					float R = e.x + 2.0 * ( 1.0 - KR ) * e.z;
					float B = e.x + 2.0 * ( 1.0 - KB ) * e.y;
					vec3 E  = vec3( R, ( e.x - KR * R - KB * B ) / KG, B ) * cv.x;
					o       = cv.y * pow( clamp( pow( clamp( dc / cv.y, 0.0, 1.0 ), vec3( 1.0 / 2.4 ) ) + E, 0.0, 1.0 ), vec3( 2.4 ) );
				}
				break;
			}
		}
		vec4 rv = uLayerRatio[ l ];
		r0      = int( rv.y );
		r1      = r0 + int( rv.z );
		for( int r = r0; r < r1; ++r )
		{
			vec4 xf = uRectXf[ r ];
			vec2 u  = ( pk - xf.xy ) * xf.z;
			vec4 b  = uRectBox[ r ];
			if( all( greaterThanEqual( u, b.xy ) ) && all( lessThan( u, b.zw ) ) )
			{
				float y = deadZone( texture( uAtlasY, u + uRectOff[ r ].xy ).r * kCode );
				o += dc * ( ( y - 512.0 ) / 511.0 * rv.x );
				break;
			}
		}
		acc += L.rgb * max( o, 0.0 );
	}
	for( int i = 0; i < uCount; ++i )
	{
		vec4 L = uLights[ i ];
		acc += L.rgb * passAt( uPasses, L.w );
	}
	for( int i = 0; i < uPrevCount; ++i )
	{
		vec4 L = uPrevLights[ i ];
		acc += L.rgb * passAt( uPrev, L.w );
	}
#ifdef ANIM_SUM
	fragColor = vec4( acc, 1.0 );// 1. prehod dvoprehodnega izrisa: vsota v locljivosti paketa (izhod v 2. prehodu)
#else
	if( uSoft != 0 )
		acc = softShoulder( acc );
	vec3 outc = srgbEncode( acc );
	if( uDither > 0.0 )
	{
		uvec2 q = uvec2( gl_FragCoord.xy + uFragOffset );
		outc += ( hash12( q ) + hash12( q + uvec2( 7919u, 104729u ) ) - 1.0 ) * uDither;
	}
	fragColor = vec4( outc, 1.0 );
#endif
}
)GLSL";
static const char* const kAnimFragmentShader[] = { kAnimDecl, kOutputHelpers, kAnimMain };
// Ko je izhod vecji od paketa (npr. 1080p paket na 4K): animirana vsota v locljivosti paketa v vmesno teksturo
// dvoprehodnega mesanja, nato isti 2. prehod kot pri staticnem dvoprehodnem mesanju (ena povecava, tonemap, dither).
// Krivulja se racuna na tekslih paketa (kot v orodju), ne na ze interpoliranem DC (odloceno 17. 12. 2026).
static const char* const kAnimSumFragmentShader[] = { kAnimDecl, "#define ANIM_SUM 1\n", kOutputHelpers, kAnimMain };

// Dvoprehodno mesanje, 1. prehod: vsota prizganih passov v locljivosti paketa (en fragment = en tekstel,
// texelFetch brez filtriranja), v vmesno teksturo RGBA32F. Linearno filtriranje je linearno, zato je
// povecava vsote (2. prehod) enaka vsoti povecanih passov (enoprehodni shader) do zaokrozevanja.
static const char* kSumFragmentShader = R"GLSL(#version 410 core
uniform sampler2DArray uPasses;
uniform sampler2DArray uPrev;
uniform vec4 uLights[ 64 ];
uniform vec4 uPrevLights[ 64 ];
uniform int uCount;
uniform int uPrevCount;
out vec4 fragColor;
void main()
{
	ivec2 p  = ivec2( gl_FragCoord.xy );
	vec3 acc = vec3( 0.0 );
	for( int i = 0; i < uCount; ++i )
	{
		vec4 L = uLights[ i ];
		acc += L.rgb * texelFetch( uPasses, ivec3( p, int( L.w ) ), 0 ).rgb;
	}
	for( int i = 0; i < uPrevCount; ++i )
	{
		vec4 L = uPrevLights[ i ];
		acc += L.rgb * texelFetch( uPrev, ivec3( p, int( L.w ) ), 0 ).rgb;
	}
	fragColor = vec4( acc, 1.0 );
}
)GLSL";

// Dvoprehodno mesanje, 2. prehod: vsota iz 1. prehoda, povecana z istim linearnim filtrom in istimi
// koordinatami (vUV) kot passi v enoprehodnem shaderju, nato isti izhod (konec kMixMain).
static const char* kUpDecl = R"GLSL(#version 410 core
uniform sampler2D uMix;
uniform int uSoft;
uniform float uDither;
uniform vec2 uFragOffset;
in vec2 vUV;
out vec4 fragColor;
)GLSL";

static const char* kUpMain = R"GLSL(
void main()
{
	vec3 acc = texture( uMix, vUV ).rgb;
	if( uSoft != 0 )
		acc = softShoulder( acc );
	vec3 outc = srgbEncode( acc );
	if( uDither > 0.0 )
	{
		uvec2 q = uvec2( gl_FragCoord.xy + uFragOffset );
		outc += ( hash12( q ) + hash12( q + uvec2( 7919u, 104729u ) ) - 1.0 ) * uDither;
	}
	fragColor = vec4( outc, 1.0 );
}
)GLSL";
static const char* const kUpFragmentShader[] = { kUpDecl, kOutputHelpers, kUpMain };

// Kopija predpomnjene slike v hostov FBO (texelFetch, brez filtriranja)
static const char* kCopyFragmentShader = R"GLSL(#version 410 core
uniform sampler2D uCache;
uniform ivec2 uOffset;
out vec4 fragColor;
void main()
{
	fragColor = texelFetch( uCache, ivec2( gl_FragCoord.xy ) - uOffset, 0 );
}
)GLSL";

// Enaka kopija, samo med nalaganjem scene po pasovih (warmTex): uWarm se nikoli ne vzorci (uWarmOn je
// vedno 0), je samo zato, da izris uporablja teksturo scene, ki se nalaga, in jo gonilnik ustvari ze
// ob prvem pasu (glej warmTex v ProcessOpenGL). Slika je enaka kot pri kCopyFragmentShader.
static const char* kCopyWarmFragmentShader = R"GLSL(#version 410 core
uniform sampler2D uCache;
uniform sampler2DArray uWarm;
uniform int uWarmOn;
uniform ivec2 uOffset;
out vec4 fragColor;
void main()
{
	fragColor = texelFetch( uCache, ivec2( gl_FragCoord.xy ) - uOffset, 0 );
	if( uWarmOn != 0 )
		fragColor.a = texelFetch( uWarm, ivec3( 0 ), 0 ).r;
}
)GLSL";

static GLuint CompileStage( GLenum type, const char* const* src, int parts )
{
	GLuint s = glCreateShader( type );
	glShaderSource( s, parts, src, nullptr );
	glCompileShader( s );
	GLint ok = 0;
	glGetShaderiv( s, GL_COMPILE_STATUS, &ok );
	if( !ok )
	{
		char log[ 2048 ];
		glGetShaderInfoLog( s, sizeof( log ), nullptr, log );
		FFGLLog::LogToHost( ( std::string( "Planet6 LightPassMixer shader error: " ) + log ).c_str() );
		glDeleteShader( s );
		return 0;
	}
	return s;
}

static GLuint LinkProgram( const char* vsSrc, const char* const* fsSrc, int fsParts = 1 )
{
	GLuint vs = CompileStage( GL_VERTEX_SHADER, &vsSrc, 1 );
	GLuint fs = CompileStage( GL_FRAGMENT_SHADER, fsSrc, fsParts );
	if( !vs || !fs )
	{
		if( vs )
			glDeleteShader( vs );
		if( fs )
			glDeleteShader( fs );
		return 0;
	}
	GLuint prog = glCreateProgram();
	glAttachShader( prog, vs );
	glAttachShader( prog, fs );
	glLinkProgram( prog );
	glDeleteShader( vs );
	glDeleteShader( fs );
	GLint ok = 0;
	glGetProgramiv( prog, GL_LINK_STATUS, &ok );
	if( !ok )
	{
		char log[ 2048 ] = { 0 };
		glGetProgramInfoLog( prog, sizeof( log ), nullptr, log );
		FFGLLog::LogToHost( ( std::string( "Planet6 LightPassMixer: shader link failed: " ) + log ).c_str() );
		glDeleteProgram( prog );
		return 0;
	}
	return prog;
}

// ------------------------------------------------------------------ dvoprehodno mesanje
// Ko je kompozicija precej vecja od paketa (npr. 720p paket v 4K kompoziciji), enoprehodni shader bere
// vsak prizgan pass v vsakem izhodnem pikslu. Dvoprehodno: 1. prehod sesteje passe v locljivosti paketa
// v vmesno teksturo, 2. prehod jo enkrat poveca. Prag in format sta izmerjena (README, Performance design).
static const GLenum kMixFormat = GL_RGBA32F;// 16 B/piksel; RGBA16F bi zaokrozil vsoto na pol float
static const int kTwoPassRatio  = 4;        // piksli kompozicije > kTwoPassRatio x piksli paketa
static const int kTwoPassWork   = 44;       // prizgani passi x (piksli kompozicije - paketa) >= kTwoPassWork x piksli paketa
static const double kMixIdleSec = 2.0;      // vmesna tekstura gre iz VRAM po toliko s brez dvoprehodnega izrisa

// Ali se dvoprehodno mesanje izplaca. Izmerjeno (M3 Pro, 13. 12. 2026, README): prihranek je ~0.0084 ms
// na prizgan pass in milijon pikslov razlike (kompozicija - paket), strosek dodatnega prehoda pa je
// sorazmeren velikosti paketa (~0.23 ms pri 720p, ~0.63 ms pri 1080p), zato prag
// prizgani x (izhod - paket) >= ~36 x paket; 44 je z rezervo za sum meritev. Pri 4x ali manj ni
// dobicka (720p v 1440p, 1080p v 4K). Pri 720p paketu v 4K: od 6 prizganih passov naprej.
static bool TwoPassPays( long long outPx, long long packPx, int lit )
{
	return outPx > packPx * kTwoPassRatio && (long long)lit * ( outPx - packPx ) >= packPx * kTwoPassWork;
}

// Samo za test (lpm_harness, lokalno orodje za razvoj, ni v gitu; prek dlsym), Arena tega ne klice: dvoprehodno -1 = samodejno (prag),
// 0 = nikoli, 1 = vedno, ko je kompozicija vecja od paketa. Stevca (samo GL nit): izrisi, ki so sli
// dvoprehodno, in VRAM vseh vmesnih tekstur.
static std::atomic< int > g_testTwoPass{ -1 };
static long long g_statTwoPass  = 0;
static long long g_statMixBytes = 0;// VRAM vseh vmesnih tekstur (AcquireMix / ReleaseMix)
extern "C" __attribute__( ( visibility( "default" ) ) ) void LpmTestSetTwoPass( int mode )
{
	g_testTwoPass.store( mode, std::memory_order_relaxed );
}
extern "C" __attribute__( ( visibility( "default" ) ) ) void LpmTestTwoPassCounters( long long* twoPassDraws, long long* mixBytes )
{
	*twoPassDraws = g_statTwoPass;
	*mixBytes     = g_statMixBytes;
}

// Vsebino vmesne teksture 1. prehod vsak frame v celoti prepise in 2. prehod jo prebere takoj za tem,
// nihce kasneje. Zato si jo instance lahko delijo, a samo v istem GL kontekstu: tam GL ukaze izvede po
// vrsti (prepis naslednje instance pride za branjem prejsnje). Konteksti v share group FBO-jev ne
// delijo, tudi zato je kljuc kontekst (in velikost). Vse iz GL niti; mutex samo za hladne klice.
struct MixTarget
{
	void* ctx  = nullptr;
	int w      = 0;
	int h      = 0;
	GLuint tex = 0;
	GLuint fbo = 0;
	int refs   = 0;
};
static std::mutex g_mixMutex;
static std::vector< std::unique_ptr< MixTarget > > g_mixTargets;

// Hladno: ob vklopu dvoprehodnega mesanja (nova scena ali velikost). nullptr = alokacija ni uspela.
static MixTarget* AcquireMix( int w, int h )
{
	void* ctx = (void*)CGLGetCurrentContext();
	std::lock_guard< std::mutex > lock( g_mixMutex );
	for( auto& m : g_mixTargets )
		if( m->ctx == ctx && m->w == w && m->h == h )
		{
			++m->refs;
			return m.get();
		}
	GLint drawFbo = 0, readFbo = 0, tex2d = 0;
	glGetIntegerv( GL_DRAW_FRAMEBUFFER_BINDING, &drawFbo );
	glGetIntegerv( GL_READ_FRAMEBUFFER_BINDING, &readFbo );
	glGetIntegerv( GL_TEXTURE_BINDING_2D, &tex2d );
	for( int i = 0; i < 16 && glGetError() != GL_NO_ERROR; ++i )
		;// napake hosta poberemo prej, da preverimo samo nasa alokacija
	std::unique_ptr< MixTarget > m( new MixTarget() );
	m->ctx  = ctx;
	m->w    = w;
	m->h    = h;
	m->refs = 1;
	glGenTextures( 1, &m->tex );
	glBindTexture( GL_TEXTURE_2D, m->tex );
	glTexImage2D( GL_TEXTURE_2D, 0, kMixFormat, w, h, 0, GL_RGBA, GL_FLOAT, nullptr );
	// isti filter in robovi kot tekstura passov: povecava je enaka kot v enoprehodnem shaderju
	glTexParameteri( GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR );
	glTexParameteri( GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR );
	glTexParameteri( GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE );
	glTexParameteri( GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE );
	glTexParameteri( GL_TEXTURE_2D, GL_TEXTURE_MAX_LEVEL, 0 );
	glBindTexture( GL_TEXTURE_2D, (GLuint)tex2d );
	glGenFramebuffers( 1, &m->fbo );
	glBindFramebuffer( GL_FRAMEBUFFER, m->fbo );
	glFramebufferTexture2D( GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, m->tex, 0 );
	const bool ok = glGetError() == GL_NO_ERROR && glCheckFramebufferStatus( GL_FRAMEBUFFER ) == GL_FRAMEBUFFER_COMPLETE;
	glBindFramebuffer( GL_DRAW_FRAMEBUFFER, (GLuint)drawFbo );
	glBindFramebuffer( GL_READ_FRAMEBUFFER, (GLuint)readFbo );
	if( !ok )
	{
		glDeleteFramebuffers( 1, &m->fbo );
		glDeleteTextures( 1, &m->tex );
		return nullptr;
	}
	g_statMixBytes += (long long)w * h * 16;
	g_mixTargets.push_back( std::move( m ) );
	return g_mixTargets.back().get();
}

// Hladno: zadnja instanca, ki teksturo spusti, jo sprosti (klic v istem kontekstu, DeInitGL ali menjava)
static void ReleaseMix( MixTarget* m )
{
	if( !m )
		return;
	std::lock_guard< std::mutex > lock( g_mixMutex );
	if( --m->refs > 0 )
		return;
	glDeleteFramebuffers( 1, &m->fbo );
	glDeleteTextures( 1, &m->tex );
	g_statMixBytes -= (long long)m->w * m->h * 16;
	for( size_t i = 0; i < g_mixTargets.size(); ++i )
		if( g_mixTargets[ i ].get() == m )
		{
			g_mixTargets.erase( g_mixTargets.begin() + (long)i );
			break;
		}
}

// Predvajalnik loopa je deljen med instancami iste scene (ista SharedScene, torej isti GL share group, in isti
// podpis datoteke): ena seja dekoderja, ena ura (zacetek prostega teka), en predpomnilnik tekstur, ena slicica na
// izhodni frame. Mirovanje: kLoopIdleSec brez animiranega izrisa katere koli instance -> predvajalnik gre (nit, seja,
// povrsine); uspava ga katera koli instanca iste skupine kontekstov, ki risi (sicer seja ze zaprla nit sama:
// LoopPlayer::kIdleSessionSec). Prizgan animiran sloj ga zbudi. Register in stevci pod g_loopMutex (hladne poti).
struct LoopShare
{
	const lpm::SharedScene* scene = nullptr;
	uint64_t sig                  = 0;
	std::string lanim;
	lpm::LoopPlayer* player = nullptr;// nullptr = mirovanje
	int refs                = 0;
	int gen                 = 0;    // nova generacija ob vsakem novem predvajalniku (instance pripravijo tabele)
	double start            = -1.0; // zacetek prostega teka (s), -1 = se ne tece
	double lastUse          = 0.0;  // zadnji animiran izris katere koli instance (s)
	// En izracun slicice na izhodni frame za vse instance z istim Loop Sync (stanje po nacinu: instance scene z
	// razlicnim Loop Sync zahtevajo razlicne slicice od istega dekoderja; priporoceno je enako nastavljeno)
	struct Clock
	{
		double stamp      = -1.0;// cas izracuna (s)
		double stampBeats = 0.0; // polozaj ure ob izracunu (beati)
		double rate       = 2.0; // hitrost ure (beati na s), ocena iz zaporednih izracunov
		int frame         = 0;
		int next          = 0;
	} clock[ 7 ];
	bool announced          = false;
	bool failLogged         = false;
	int preparing           = 0;// instance v LoopReady brez zaklepa: mirovanje predvajalnika ne sprosti
};
static std::mutex g_loopMutex;
static std::vector< std::unique_ptr< LoopShare > > g_loopShares;
static const double kLoopIdleSec = 3.0;
static const double kLoopSweepSec = 0.5;// pregled mirovanja na instanco najvec tako pogosto (CGL poizvedba in sprehod)
static const double kLoopSameFrameSec = 0.003;// klici instanc v tem razmiku so isti izhodni frame (en izracun)
// Loop Sync: Free = lastni fps loopa (prosti tek), sicer cel loop traja toliko udarcev skupne ure (BeatClock)
static const int kLoopSyncCount                         = 7;
static const char* const kLoopSyncNames[ kLoopSyncCount ] = { "Free", "1/2 beat", "1 beat", "2 beats", "1 bar", "2 bars", "4 bars" };
static const double kLoopSyncBeats[ kLoopSyncCount ]     = { 0.0, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0 };

// Samo za test (lpm_harness, prek dlsym), Arena tega ne klice: animiran loop. LpmTestSetLoopFrame(f >= 0)
// zahteva slicico f (namesto proste ure), -1 = prosti tek. LpmTestLoopStatus: slicica zadnjega animiranega
// izrisa (-1 = staticen), zivi predvajalniki, niti in seje dekoderja. LpmTestLoopFault: vbrizgana napaka.
static std::atomic< int > g_testLoopFrame{ -1 };
static std::atomic< int > g_statLoopFrame{ -1 };
static std::atomic< int > g_statLoopWant{ -1 };// zahtevana slicica zadnjega animiranega izrisa
extern "C" __attribute__( ( visibility( "default" ) ) ) void LpmTestSetLoopFrame( int frame )
{
	g_testLoopFrame.store( frame, std::memory_order_relaxed );
}
extern "C" __attribute__( ( visibility( "default" ) ) ) void LpmTestLoopStatus( int* frame, int* live, int* threads, int* sessions )
{
	*frame    = g_statLoopFrame.load();
	*live     = lpm::LoopPlayer::LiveCount();
	*threads  = lpm::LoopPlayer::ThreadCount();
	*sessions = lpm::LoopPlayer::SessionCount();
}
extern "C" __attribute__( ( visibility( "default" ) ) ) int LpmTestLoopWant()
{
	return g_statLoopWant.load();
}
extern "C" __attribute__( ( visibility( "default" ) ) ) void LpmTestLoopFault( int kind )
{
	lpm::LoopPlayer::SetTestFault( kind );
}

// Nacin skupne ure v log (hladno: samo ob spremembi, enkrat za vse instance). Brez tega bi FX
// tiho tekli po privzetih 120 BPM, ce host ne poslje SetBeatInfo, in test pri 120 ne bi nic dokazal.
static void ReportClockMode( int mode, float freeBpm, float rawBpm, float rawPhase )
{
	char msg[ 192 ];
	if( mode == lpm::CLOCK_LIVE )
		std::snprintf( msg, sizeof( msg ), "Planet6 LightPassMixer: clock follows the host bar phase" );
	else if( mode == lpm::CLOCK_PHASE_FROZEN )
		std::snprintf( msg, sizeof( msg ), "Planet6 LightPassMixer: clock: host bar phase stopped moving (transport stopped?), FX free-run at %.1f BPM", freeBpm );
	else if( mode == lpm::CLOCK_PHASE_INVALID )
		std::snprintf( msg, sizeof( msg ), "Planet6 LightPassMixer: clock: host sent an invalid bar phase (%g), FX free-run at %.1f BPM", rawPhase, freeBpm );
	else if( mode == lpm::CLOCK_NO_HOST )
		std::snprintf( msg, sizeof( msg ), "Planet6 LightPassMixer: clock: no rendering instance receives beat info from the host, FX free-run at %.1f BPM (%s)",
					   freeBpm, rawBpm > 0.0f ? "last host BPM" : "host never sent a valid BPM" );
	else
		std::snprintf( msg, sizeof( msg ), "Planet6 LightPassMixer: clock: host sent an invalid BPM (%g), FX free-run at %.1f BPM", rawBpm, freeBpm );
	FFGLLog::LogToHost( msg );
}

// Samo za test (lpm_harness, prek dlsym): lazna ura za stetje nalaganja brez napredka v sekundah
// (< 0 = prava ura). Arena tega ne klice; bere se samo med nalaganjem (PumpScene).
static std::atomic< double > g_testPumpClock{ -1.0 };
extern "C" __attribute__( ( visibility( "default" ) ) ) void LpmTestSetPumpClock( double seconds )
{
	g_testPumpClock.store( seconds, std::memory_order_relaxed );
}

// ------------------------------------------------------------------ parametri

void LightPassMixer::AddRangedParam( unsigned int index, const char* name, float def, float lo, float hi )
{
	SetParamInfo( index, name, FF_TYPE_STANDARD, def );
	// SDK privzeto vrednost STANDARD parametra prireze na 0..1; popravimo jo (isti obhod kot Color Grade)
	if( def < 0.0f || def > 1.0f )
	{
		ParamInfo* info = FindParamInfo( index );
		if( info != nullptr )
			info->defaultFloatVal = def;
	}
	SetParamRange( index, lo, hi );
	values[ index ].store( def );
}

void LightPassMixer::AddOptionParam( unsigned int index, const char* name, const char* const* names, int count, int def )
{
	SetOptionParamInfo( index, name, (unsigned int)count, (float)def );
	for( int e = 0; e < count; ++e )
		SetParamElementInfo( index, (unsigned int)e, names[ e ], (float)e );
	values[ index ].store( (float)def );
}

// Rezervirano mesto v bloku: skrito, brez ucinka. Kasneje ga lahko zamenja nov parameter istega
// bloka, ne da bi premaknili ostale (Arena shrani vrednosti po indeksu).
void LightPassMixer::AddSpareParam( unsigned int index, const char* name, const char* group )
{
	SetParamInfo( index, name, FF_TYPE_STANDARD, 0.0f );
	SetParamVisibility( index, false, false );
	if( group )
		SetParamGroup( index, group );
}

void LightPassMixer::AddToggleParam( unsigned int index, const char* name, bool def, const char* group )
{
	SetParamInfo( index, name, FF_TYPE_BOOLEAN, def );
	values[ index ].store( def ? 1.0f : 0.0f );
	if( group )
		SetParamGroup( index, group );
}

// RGB izbirnik: Arena ga narise za 3 zaporedne parametre RED/GREEN/BLUE (vrednosti sRGB 0..1).
// Vsak kanal je svoj parameter, zato ga lahko mapiras na svoj gumb na kontrolerju.
void LightPassMixer::AddRgbParam( unsigned int first, const char* name, float r, float g, float b, const char* group )
{
	const std::string n( name );
	SetParamInfo( first, n.c_str(), FF_TYPE_RED, r );
	SetParamInfo( first + 1, ( n + " Green" ).c_str(), FF_TYPE_GREEN, g );
	SetParamInfo( first + 2, ( n + " Blue" ).c_str(), FF_TYPE_BLUE, b );
	values[ first ].store( r );
	values[ first + 1 ].store( g );
	values[ first + 2 ].store( b );
	for( unsigned int i = 0; i < 3; ++i )
		if( group )
			SetParamGroup( first + i, group );
}

LightPassMixer::LightPassMixer()
{
	SetMinInputs( 0 );
	SetMaxInputs( 0 );

	for( unsigned int i = 0; i < kNumParams; ++i )
		values[ i ].store( 0.0f );
	std::fill( smoothGain, smoothGain + kMaxLayers * 3, 0.0f );
	std::fill( fadeRef, fadeRef + kMaxLayers, 0.0f );
	std::fill( fxLevel, fxLevel + kMaxLayers, 1.0f );
	std::fill( colIndex, colIndex + kMaxLayers, -1 );
	std::fill( lightsData, lightsData + kMaxLayers * 4, 0.0f );
	std::fill( prevData, prevData + kMaxLayers * 4, 0.0f );
	std::fill( prevFrozenLights, prevFrozenLights + kMaxLayers * 4, 0.0f );
	std::fill( lastLights, lastLights + kMaxLayers * 4, 0.0f );
	std::fill( groupFirst, groupFirst + kMaxGroups, 0 );
	std::fill( groupSize, groupSize + kMaxGroups, 0 );
	std::fill( layerAnim, layerAnim + kMaxLayers, (unsigned char)0 );
	std::fill( animData, animData + kMaxLayers * 4, 0.0f );
	std::fill( staticData, staticData + kMaxLayers * 4, 0.0f );
	for( int p = 0; p < kPaletteCount; ++p )
		for( int s = 0; s < kPalettes[ p ].count; ++s )
			paletteLab[ p ][ s ] = HexToOklab( kPalettes[ p ].hex[ s ] );

	// ---- 1. vrh: kar se igra na celotni sceni (indeksi zamrznjeni od v4, glej tools/params_v4.txt)
	SetFileParamInfo( P_SCENE, "Scene", { "lpack" }, "" );
	AddRangedParam( P_MASTER, "Master", 100.0f, 0.0f, 100.0f );
	AddToggleParam( P_BLACKOUT, "Blackout", false, nullptr );
	AddRangedParam( P_FADE, "Fade", 0.0f, 0.0f, 2.0f );
	AddRgbParam( P_ALL_R, "All Color", 1.0f, 1.0f, 1.0f, nullptr );
	AddRangedParam( P_ALL_MIX, "All Color Mix", 0.0f, 0.0f, 100.0f );
	AddRangedParam( P_SCENE_FADE, "Scene Fade", 1.0f, 0.0f, 10.0f );// v4.1: na mestu "Spare 1"
	AddToggleParam( P_LOOP, "Loop", true, nullptr );// v4.2: na mestu "Spare 2"; brez .lanim brez ucinka

	// ---- 2. trakovi: dimmer skupine in tik pod njim njena barva (vedno vidno, brez skupine)
	for( int g = 0; g < kMaxGroups; ++g )
	{
		const std::string pre = "G" + std::to_string( g + 1 ) + " ";
		AddRangedParam( StripId( g, S_DIMMER ), ( pre + "Dimmer" ).c_str(), 100.0f, 0.0f, 100.0f );
		SetParamInfo( StripId( g, S_HUE ), ( pre + "Color" ).c_str(), FF_TYPE_HUE, 0.0f );
		SetParamInfo( StripId( g, S_SAT ), ( pre + "Color Sat" ).c_str(), FF_TYPE_SATURATION, 0.0f );
		SetParamInfo( StripId( g, S_BRI ), ( pre + "Color Bri" ).c_str(), FF_TYPE_BRIGHTNESS, 1.0f );
		SetParamInfo( StripId( g, S_ALPHA ), ( pre + "Color Alpha" ).c_str(), FF_TYPE_ALPHA, 1.0f );
		values[ StripId( g, S_BRI ) ].store( 1.0f );
		values[ StripId( g, S_ALPHA ) ].store( 1.0f );
	}

	// ---- 3. dimmer FX A in B: nastavitve, nato stikala "katere skupine so v efektu"
	for( int f = 0; f < 2; ++f )
	{
		const char* group     = f == 0 ? "FX A" : "FX B";
		const std::string pre = std::string( group ) + " ";
		AddOptionParam( FxId( f, F_FORM ), ( pre + "Form" ).c_str(), kFormNames, FORM_COUNT, f == 0 ? FORM_CHASE : FORM_WAVE );
		AddOptionParam( FxId( f, F_RATE ), ( pre + "Rate" ).c_str(), kRateNames, kRateCount, 4 );
		AddRangedParam( FxId( f, F_SIZE ), ( pre + "Size" ).c_str(), 100.0f, 0.0f, 100.0f );
		AddRangedParam( FxId( f, F_PHASE ), ( pre + "Phase" ).c_str(), 360.0f, 0.0f, 720.0f );
		AddRangedParam( FxId( f, F_WIDTH ), ( pre + "Width" ).c_str(), 50.0f, 0.0f, 100.0f );
		AddOptionParam( FxId( f, F_DIR ), ( pre + "Dir" ).c_str(), kDirNames, DIR_COUNT, DIR_FWD );
		AddSpareParam( FxId( f, F_SPARE1 ), ( pre + "Spare 1" ).c_str(), group );
		AddSpareParam( FxId( f, F_SPARE2 ), ( pre + "Spare 2" ).c_str(), group );
		for( unsigned int p = F_FORM; p <= F_DIR; ++p )
			SetParamGroup( FxId( f, p ), group );
		for( int g = 0; g < kMaxGroups; ++g )
			AddToggleParam( FxMemberId( f, g ), ( "G" + std::to_string( g + 1 ) + " " + pre.substr( 0, 4 ) ).c_str(), false, group );
	}

	// ---- 4. barvni FX
	static const char* const kColGroup = "Color FX";
	AddOptionParam( ColId( C_MODE ), "Col Mode", kColModeNames, COL_MODE_COUNT, COL_STEP );
	static const char* kPaletteNames[ kPaletteCount ];
	for( int p = 0; p < kPaletteCount; ++p )
		kPaletteNames[ p ] = kPalettes[ p ].name;
	AddOptionParam( ColId( C_PALETTE ), "Col Palette", kPaletteNames, kPaletteCount, 0 );
	AddOptionParam( ColId( C_RATE ), "Col Rate", kRateNames, kRateCount, 2 );
	AddRangedParam( ColId( C_PHASE ), "Col Phase", 360.0f, 0.0f, 720.0f );
	AddRangedParam( ColId( C_SIZE ), "Col Size", 100.0f, 0.0f, 100.0f );
	for( unsigned int p = C_MODE; p <= C_SIZE; ++p )
		SetParamGroup( ColId( p ), kColGroup );
	AddRgbParam( ColId( C_A_R ), "Color A", 1.0f, 0.0f, 0.0f, kColGroup );// privzeto rdeca -> modra
	AddRgbParam( ColId( C_B_R ), "Color B", 0.0f, 0.0f, 1.0f, kColGroup );
	AddSpareParam( ColId( C_SPARE1 ), "Col Spare 1", kColGroup );
	AddSpareParam( ColId( C_SPARE2 ), "Col Spare 2", kColGroup );
	for( int g = 0; g < kMaxGroups; ++g )
		AddToggleParam( ColMemberId( g ), ( "G" + std::to_string( g + 1 ) + " Col FX" ).c_str(), false, kColGroup );

	// ---- 5. Flash
	for( int g = 0; g < kMaxGroups; ++g )
		AddToggleParam( FlashId( g ), ( "G" + std::to_string( g + 1 ) + " Flash" ).c_str(), false, "Flash" );
	AddSpareParam( kFlashBase + L_SPARE1, "Flash Spare 1", "Flash" );

	// ---- 6. izhod: nastavitve, ki jih med showom ne igras
	AddRangedParam( OutId( O_EXPOSURE ), "Exposure", 0.0f, -4.0f, 4.0f );
	static const char* const kTonemapNames[] = { "Clip (Standard)", "Soft shoulder" };
	AddOptionParam( OutId( O_TONEMAP ), "Tonemap", kTonemapNames, 2, 0 );
	AddToggleParam( OutId( O_DITHER ), "Dither", true, nullptr );
	AddOptionParam( OutId( O_LOOP_SYNC ), "Loop Sync", kLoopSyncNames, kLoopSyncCount, 0 );// v4.2, dodano na konec
	for( unsigned int p = 0; p < O_COUNT; ++p )
		SetParamGroup( OutId( p ), "Output" );
}

LightPassMixer::~LightPassMixer()
{
	// GL vire sprosti DeInitGL (tam je kontekst zagotovo aktiven)
}

// ------------------------------------------------------------------ GL zivljenjski cikel

FFResult LightPassMixer::InitGL( const FFGLViewportStruct* vp )
{
	currentViewport = *vp;

	program     = LinkProgram( kVertexShader, kFragmentShader, 3 );
	copyProgram = LinkProgram( kVertexShader, &kCopyFragmentShader );
	copyWarmProgram = LinkProgram( kVertexShader, &kCopyWarmFragmentShader );
	sumProgram      = LinkProgram( kVertexShader, &kSumFragmentShader );
	upProgram       = LinkProgram( kVertexShader, kUpFragmentShader, 3 );
	if( !program || !copyProgram || !copyWarmProgram || !sumProgram || !upProgram )
	{
		FFGLLog::LogToHost( !program ? "Planet6 LightPassMixer: InitGL failed (mix shader), the instance is not created"
									 : ( !sumProgram || !upProgram ) ? "Planet6 LightPassMixer: InitGL failed (two-pass mix shader), the instance is not created"
																	 : "Planet6 LightPassMixer: InitGL failed (cache copy shader), the instance is not created" );
		DeInitGL();
		return FF_FAIL;
	}
	locCopyOffset = glGetUniformLocation( copyProgram, "uOffset" );
	glUseProgram( copyProgram );
	glUniform1i( glGetUniformLocation( copyProgram, "uCache" ), 0 );
	locCopyWarmOffset = glGetUniformLocation( copyWarmProgram, "uOffset" );
	glUseProgram( copyWarmProgram );
	glUniform1i( glGetUniformLocation( copyWarmProgram, "uCache" ), 0 );
	glUniform1i( glGetUniformLocation( copyWarmProgram, "uWarm" ), 1 );
	glUniform1i( glGetUniformLocation( copyWarmProgram, "uWarmOn" ), 0 );
	glUseProgram( 0 );

	// Lokacije uniformov enkrat, ne v vsakem frame-u
	locLights     = glGetUniformLocation( program, "uLights" );
	locPrevLights = glGetUniformLocation( program, "uPrevLights" );
	locPrevCount  = glGetUniformLocation( program, "uPrevCount" );
	locCount  = glGetUniformLocation( program, "uCount" );
	locSoft   = glGetUniformLocation( program, "uSoft" );
	locDither = glGetUniformLocation( program, "uDither" );
	locFragOffset = glGetUniformLocation( program, "uFragOffset" );
	glUseProgram( program );
	glUniform1i( glGetUniformLocation( program, "uPasses" ), 0 );
	glUniform1i( glGetUniformLocation( program, "uPrev" ), 1 );
	locSumLights     = glGetUniformLocation( sumProgram, "uLights" );
	locSumPrevLights = glGetUniformLocation( sumProgram, "uPrevLights" );
	locSumCount      = glGetUniformLocation( sumProgram, "uCount" );
	locSumPrevCount  = glGetUniformLocation( sumProgram, "uPrevCount" );
	glUseProgram( sumProgram );
	glUniform1i( glGetUniformLocation( sumProgram, "uPasses" ), 0 );
	glUniform1i( glGetUniformLocation( sumProgram, "uPrev" ), 1 );
	locUpSoft       = glGetUniformLocation( upProgram, "uSoft" );
	locUpDither     = glGetUniformLocation( upProgram, "uDither" );
	locUpFragOffset = glGetUniformLocation( upProgram, "uFragOffset" );
	glUseProgram( upProgram );
	glUniform1i( glGetUniformLocation( upProgram, "uMix" ), 0 );
	glUseProgram( 0 );

	glGenVertexArrays( 1, &vao );

	// Ce je host sceno nastavil pred InitGL, jo nalozimo v prvem frame-u
	{
		std::lock_guard< std::mutex > lock( pathMutex );
		if( !pendingPath.empty() )
			sceneDirty.store( true );
	}
	return FF_SUCCESS;
}

void LightPassMixer::ReleaseScene()
{
	StopLoop();
	loopScene  = nullptr;
	loopKnown  = false;
	loopFailed = false;
	std::fill( layerAnim, layerAnim + kMaxLayers, (unsigned char)0 );
	lpm::SceneCache::Release( nextScene );
	lpm::SceneCache::Release( scene );
	lpm::SceneCache::Release( prevScene );
	nextScene      = nullptr;
	scene          = nullptr;
	prevScene      = nullptr;
	prevFrozen     = 0;
	sceneMix       = 1.0f;
	announcedReady = false;
	groupCount     = 0;
	lastCount      = -1;// naslednji frame gotovo narisemo na novo
	cacheValid     = false;
	std::fill( smoothGain, smoothGain + kMaxLayers * 3, 0.0f );
	std::fill( fadeRef, fadeRef + kMaxLayers, 0.0f );
}

FFResult LightPassMixer::DeInitGL()
{
	ReleaseScene();
	ReleaseMix( mix );
	mix = nullptr;
	if( sumProgram )
		glDeleteProgram( sumProgram );
	if( upProgram )
		glDeleteProgram( upProgram );
	sumProgram = upProgram = 0;
	if( animProgram )
		glDeleteProgram( animProgram );
	if( animSumProgram )
		glDeleteProgram( animSumProgram );
	animProgram = animSumProgram = 0;
	if( program )
		glDeleteProgram( program );
	if( copyProgram )
		glDeleteProgram( copyProgram );
	if( copyWarmProgram )
		glDeleteProgram( copyWarmProgram );
	if( vao )
		glDeleteVertexArrays( 1, &vao );
	if( cacheFbo )
		glDeleteFramebuffers( 1, &cacheFbo );
	if( cacheTex )
		glDeleteTextures( 1, &cacheTex );
	program = copyProgram = copyWarmProgram = vao = cacheFbo = cacheTex = 0;
	cacheW = cacheH = 0;
	cacheFailW = cacheFailH = 0;
	cacheValid      = false;
	return FF_SUCCESS;
}

unsigned int LightPassMixer::Resize( const FFGLViewportStruct* vp )
{
	currentViewport = *vp;
	cacheValid      = false;
	return FF_SUCCESS;
}

bool LightPassMixer::EnsureCache()
{
	const int w = (int)currentViewport.width;
	const int h = (int)currentViewport.height;
	if( cacheTex && cacheW == w && cacheH == h )
		return true;
	if( w <= 0 || h <= 0 || ( w == cacheFailW && h == cacheFailH ) )
		return false;
	if( !cacheTex )
		glGenTextures( 1, &cacheTex );
	for( int i = 0; i < 16 && glGetError() != GL_NO_ERROR; ++i )
		;// napake hosta poberemo prej, da preverimo samo nasa alokacija (hladna pot)
	if( !cacheFbo )
		glGenFramebuffers( 1, &cacheFbo );
	// RGB10_A2: 4 B/piksel, 10 bitov na kanal (dovolj tudi za 16 bpc kompozicijo z ditherjem)
	glBindTexture( GL_TEXTURE_2D, cacheTex );
	glTexImage2D( GL_TEXTURE_2D, 0, GL_RGB10_A2, w, h, 0, GL_RGBA, GL_UNSIGNED_INT_2_10_10_10_REV, nullptr );
	glTexParameteri( GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST );
	glTexParameteri( GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST );
	glTexParameteri( GL_TEXTURE_2D, GL_TEXTURE_MAX_LEVEL, 0 );
	glBindTexture( GL_TEXTURE_2D, 0 );
	glBindFramebuffer( GL_FRAMEBUFFER, cacheFbo );
	glFramebufferTexture2D( GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, cacheTex, 0 );
	if( glGetError() != GL_NO_ERROR || glCheckFramebufferStatus( GL_FRAMEBUFFER ) != GL_FRAMEBUFFER_COMPLETE )
	{
		// npr. premalo VRAM pri veliki resoluciji: brez predpomnilnika (risemo vsak frame naravnost)
		glDeleteTextures( 1, &cacheTex );
		cacheTex   = 0;
		cacheW     = 0;
		cacheH     = 0;
		cacheFailW = w;
		cacheFailH = h;
		FFGLLog::LogToHost( "Planet6 LightPassMixer: output cache allocation failed, drawing every frame" );
		return false;// klicatelj nastavi FBO nazaj na hostovega
	}
	cacheW = w;
	cacheH = h;
	return true;// klicatelj takoj nastavi FBO nazaj na hostovega
}

// ------------------------------------------------------------------ scena

// Nova scena (npr. isto prizorisce z drugim ozadjem): ce ze kaj risemo, staro sliko obdrzimo,
// dokler nova ni v celoti na GPU, nato v casu Scene Fade pretopimo (0 = rez v enem frame-u). Ce ima
// nova scena enako postavitev skupin (isto stevilo passov na skupino), ostanejo tudi nivoji luci.
void LightPassMixer::BeginLoad()
{
	std::string path;
	{
		std::lock_guard< std::mutex > lock( pathMutex );
		path = pendingPath;
		sceneDirty.store( false );
	}
	lpm::SceneCache::Release( nextScene );// novejsa zahteva prekine nalaganje prejsnje
	nextScene = nullptr;
	if( path.empty() )
	{
		ReleaseScene();
		loadFailed.store( false );
		loadedSig.store( 0 );
		ApplySceneNames();
		return;
	}

	std::string err;
	lpm::SharedScene* s = lpm::SceneCache::Acquire( path, kMaxLayers, err );
	if( !s )
	{
		loadFailed.store( true );
		FFGLLog::LogToHost( ( "Planet6 LightPassMixer: cannot load " + path + ": " + err + ( scene ? " (keeping the current scene)" : "" ) ).c_str() );
		return;// trenutna scena (ce je) ostane na izhodu
	}
	loadFailed.store( false );
	loadedSig.store( s->sig );
	loadProgress   = -1;
	loadStallSec   = 0.0;
	slowLoadLogged = false;
	if( scene )
	{
		nextScene = s;// zamenjamo, ko bo nalozena (PumpScene)
		return;
	}
	// prvo nalaganje: passi se prizigajo sproti, kot pridejo na GPU
	scene          = s;
	announcedReady = false;
	TakeGroups( s );
	ApplySceneNames();
}

bool LightPassMixer::TakeGroups( const lpm::SharedScene* s )
{
	const int n = std::min( (int)s->groups.size(), kMaxGroups );
	if( (int)s->groups.size() > kMaxGroups )
		FFGLLog::LogToHost( "Planet6 LightPassMixer: scene has more than 8 groups, extra groups are ignored" );
	bool same = n == groupCount;
	for( int g = 0; g < n; ++g )
	{
		const lpm::LpackGroup& G = s->groups[ g ];
		same                     = same && groupFirst[ g ] == G.first && groupSize[ g ] == G.count;
		if( same && groupName[ g ] != G.name )
			FFGLLog::LogToHost( ( "Planet6 LightPassMixer: group " + std::to_string( g + 1 ) + " is now '" + G.name + "' (was '" +
								  groupName[ g ] + "'), check the group order in the export" )
									.c_str() );
		groupFirst[ g ] = G.first;
		groupSize[ g ]  = G.count;
		groupName[ g ]  = G.name;
	}
	groupCount = n;
	// Passi zunaj uporabnih skupin ostanejo vedno temni: "ready" v logu tega ne bi pokazal
	int covered = 0;
	for( int g = 0; g < n; ++g )
		covered += groupSize[ g ];
	if( n == 0 )
		FFGLLog::LogToHost( ( "Planet6 LightPassMixer: " + s->path + " has no light groups, nothing can be lit (check the export)" ).c_str() );
	else if( covered < s->layers )
		FFGLLog::LogToHost( ( "Planet6 LightPassMixer: " + std::to_string( s->layers - covered ) + " of " + std::to_string( s->layers ) +
							  " passes in " + s->path + " are in no usable group and stay dark" )
								.c_str() );
	return same;
}

void LightPassMixer::AnnounceReady( const lpm::SharedScene* s )
{
	FFGLLog::LogToHost( ( "Planet6 LightPassMixer: ready " + std::to_string( s->layers ) + " passes " + std::to_string( s->width ) + "x" +
						  std::to_string( s->height ) + ", VRAM " + std::to_string( (long long)s->layers * s->width * s->height * 4 / 1048576 ) +
						  " MB (shared by " + std::to_string( s->refs ) + " instance(s))" )
							.c_str() );
}

void LightPassMixer::PumpScene()
{
	// Nalaganje, ki se ne premakne (zataknjen omrezni disk), bi sicer tiho obdrzalo staro sceno.
	// Stejemo samo cas med klici PumpScene (najvec 0.5 s na klic), zato klip, ki ne rise, ali
	// pocasen, a delujoc disk ne sprozi lazne napake; vsak nov sloj na GPU stetje ponastavi.
	const lpm::SharedScene* loading = nextScene ? nextScene : scene;
	const double testClock          = g_testPumpClock.load( std::memory_order_relaxed );
	const double pumpNow            = testClock >= 0.0 ? testClock : std::chrono::duration< double >( std::chrono::steady_clock::now().time_since_epoch() ).count();
	const int done                  = loading->uploaded.load();
	if( done != loadProgress )
	{
		loadProgress = done;
		loadStallSec = 0.0;
	}
	else
		loadStallSec += std::min( std::max( pumpNow - lastPump, 0.0 ), 0.5 );
	lastPump = pumpNow;
	if( !slowLoadLogged && loadStallSec > 10.0 )
	{
		slowLoadLogged = true;
		FFGLLog::LogToHost( ( "Planet6 LightPassMixer: loading " + loading->path + " made no progress for 10 s (" + std::to_string( done ) + " of " +
							  std::to_string( loading->layers ) + " passes on the GPU)" + ( nextScene ? ", keeping the current scene" : "" ) )
								.c_str() );
	}
	if( nextScene )
	{
		if( nextScene->Failed() )
		{
			// branje nove scene ni uspelo (disk odklopljen med nalaganjem): trenutna ostane
			FFGLLog::LogToHost( ( "Planet6 LightPassMixer: cannot load " + nextScene->path + ": read error (keeping the current scene)" ).c_str() );
			lpm::SceneCache::Release( nextScene );
			nextScene = nullptr;
			loadFailed.store( true );
			return;
		}
		if( !lpm::SceneCache::Pump( nextScene ) )
			return;
		// nova scena je v celoti na GPU: od tega frame-a je glavna. Ce pretapljanje se tece, ga
		// prekinemo (ostanek najstarejse scene izgine), trenutna scena pa postane stara.
		lpm::SceneCache::Release( prevScene );
		prevScene  = nullptr;
		prevFrozen = 0;
		if( V( P_SCENE_FADE ) >= kFadeOff )
		{
			// zamrznjene luci stare scene, ce bo nova imela drugo postavitev (stari indeksi ne veljajo)
			for( int g = 0; g < groupCount; ++g )
				for( int k = 0; k < groupSize[ g ]; ++k )
				{
					const int layer = groupFirst[ g ] + k;
					const float* sg = smoothGain + layer * 3;
					if( layer >= scene->uploaded.load() || sg[ 0 ] + sg[ 1 ] + sg[ 2 ] < 1e-6f || prevFrozen >= kMaxLayers )
						continue;
					float* P = prevFrozenLights + prevFrozen * 4;
					P[ 0 ]   = sg[ 0 ];
					P[ 1 ]   = sg[ 1 ];
					P[ 2 ]   = sg[ 2 ];
					P[ 3 ]   = (float)layer;
					++prevFrozen;
				}
			prevScene = scene;
			sceneMix  = 0.0f;
		}
		else
			lpm::SceneCache::Release( scene );
		scene          = nextScene;
		nextScene      = nullptr;
		announcedReady = true;
		prevLive       = TakeGroups( scene );
		if( !prevLive )
		{
			// druga postavitev passov: nivoji starih indeksov ne veljajo vec (nova scena pride iz crnine)
			std::fill( smoothGain, smoothGain + kMaxLayers * 3, 0.0f );
			std::fill( fadeRef, fadeRef + kMaxLayers, 0.0f );
		}
		lastCount  = -1;
		cacheValid = false;
		ApplySceneNames();
		AnnounceReady( scene );
		return;
	}
	if( scene->Failed() )
	{
		// prvo nalaganje se je ustavilo: ostanejo sloji, ki so ze na GPU; isto pot lahko izberes znova
		FFGLLog::LogToHost( ( "Planet6 LightPassMixer: cannot load " + scene->path + ": read error, scene is incomplete" ).c_str() );
		announcedReady = true;
		loadFailed.store( true );
		return;
	}
	if( !lpm::SceneCache::Pump( scene ) )
		return;
	announcedReady = true;
	AnnounceReady( scene );
}

void LightPassMixer::EndSceneFade()
{
	lpm::SceneCache::Release( prevScene );
	prevScene  = nullptr;
	prevFrozen = 0;
	sceneMix   = 1.0f;
	lastCount  = -1;// naslednji frame narisemo samo novo sceno
	cacheValid = false;
}

// Prikazna imena po sceni: dimmer in stikala nosijo ime skupine iz Blenderja (znotraj bloka FX A
// je stikalo samo "Column LEDs", brez koncnice, ki bi jo Arena odrezala). Barva je tik pod svojim
// dimmerjem, zato je njeno ime samo "Color". Neuporabljeni sloti so skriti; brez scene so vidni vsi
// s staticnimi imeni (G1 Dimmer ...), da je postavitev razvidna.
void LightPassMixer::ApplySceneNames()
{
	for( int g = 0; g < kMaxGroups; ++g )
	{
		const bool used          = g < groupCount;
		const bool show          = used || groupCount == 0;
		const std::string name   = used ? groupName[ g ] : std::string();
		const std::string color  = used ? std::string( "Color" ) : std::string();
		const unsigned int ids[] = { StripId( g, S_DIMMER ), FxMemberId( 0, g ), FxMemberId( 1, g ), ColMemberId( g ), FlashId( g ) };
		for( unsigned int id : ids )
		{
			SetParamDisplayName( id, name, true );
			SetParamVisibility( id, show, true );
		}
		// barvni izbirnik: ime in vidnost na vseh stirih delih (Arena bere hue, ostali naj se ujemajo)
		for( unsigned int p = S_HUE; p <= S_ALPHA; ++p )
		{
			SetParamDisplayName( StripId( g, p ), color, true );
			SetParamVisibility( StripId( g, p ), show, true );
		}
	}
}

// Color A in B sta smiselna samo pri paleti A-B (druge palete imajo svoje barve). Skrivamo samo
// po nacinu, nikoli po stanju stikal: vrstice med igranjem ne smejo skakati pod prstom.
void LightPassMixer::UpdateModeRows()
{
	const int show = (int)( V( ColId( C_PALETTE ) ) + 0.5f ) == 0 ? 1 : 0;
	if( show == shownColorAB )
		return;
	shownColorAB = show;
	for( unsigned int p = C_A_R; p <= C_B_B; ++p )
		SetParamVisibility( ColId( p ), show != 0, true );
}

// Besedilo vrednosti v Areni ("100%", "360 deg", "+0.5 EV", "0.50 s", RGB 0-255) namesto "100.000000".
// Samo ASCII, ker Arena besedila ne dekodira nujno kot UTF-8.
char* LightPassMixer::GetParameterDisplay( unsigned int index )
{
	if( index >= kNumParams )
		return CFFGLPlugin::GetParameterDisplay( index );
	// medpomnilnik na nit: Arena lahko sprasuje iz vec niti hkrati, host besedilo takoj kopira
	static thread_local char displayOut[ 32 ];
	const float v = V( index );
	bool percent  = index == P_MASTER || index == P_ALL_MIX || index == ColId( C_SIZE );
	const bool rgb = ( index >= P_ALL_R && index <= P_ALL_B ) || ( index >= ColId( C_A_R ) && index <= ColId( C_B_B ) );
	bool degrees  = index == ColId( C_PHASE );
	for( int g = 0; g < kMaxGroups; ++g )
		percent = percent || index == StripId( g, S_DIMMER );
	for( int f = 0; f < 2; ++f )
	{
		percent = percent || index == FxId( f, F_SIZE ) || index == FxId( f, F_WIDTH );
		degrees = degrees || index == FxId( f, F_PHASE );
	}
	if( percent )
		std::snprintf( displayOut, sizeof( displayOut ), "%.0f%%", v );
	else if( rgb )
		std::snprintf( displayOut, sizeof( displayOut ), "%.0f", v * 255.0f );
	else if( degrees )
		std::snprintf( displayOut, sizeof( displayOut ), "%.0f deg", v );
	else if( index == OutId( O_EXPOSURE ) )
		std::snprintf( displayOut, sizeof( displayOut ), "%+.1f EV", v );
	else if( index == P_FADE && v < kFadeOff )
		std::snprintf( displayOut, sizeof( displayOut ), "Off" );
	else if( index == P_FADE )
		std::snprintf( displayOut, sizeof( displayOut ), "%.2f s", v );
	else if( index == P_SCENE_FADE && v < kFadeOff )
		std::snprintf( displayOut, sizeof( displayOut ), "Cut" );
	else if( index == P_SCENE_FADE )
		std::snprintf( displayOut, sizeof( displayOut ), "%.1f s", v );
	else
		return CFFGLPlugin::GetParameterDisplay( index );
	return displayOut;
}

// PERF-HOT-BEGIN
int LightPassMixer::BuildLights( double dt, int uploadedLayers )
{
	const bool blackout = V( P_BLACKOUT ) > 0.5f;
	const float master  = V( P_MASTER ) * 0.01f;
	const float base0   = blackout ? 0.0f : master * master * std::exp2( V( OutId( O_EXPOSURE ) ) );// kvadratni zakon
	const float fade    = V( P_FADE );
	const bool fading   = fade >= kFadeOff;// pod pragom je Fade izklopljen (Arena kaze "Off")
	const float release = fading ? 1.0f - std::exp( (float)-dt / fade ) : 1.0f;
	const float attack  = fading ? 1.0f - std::exp( (float)-dt / ( fade * 0.25f ) ) : 1.0f;

	// ---- dimmer FX: nivo na pass, vrstni red izbire = skupine po vrsti, fiksture po vrsti
	for( int l = 0; l < kMaxLayers; ++l )
	{
		fxLevel[ l ]  = 1.0f;
		colIndex[ l ] = -1;
	}
	for( int f = 0; f < 2; ++f )
	{
		FxParams p;
		p.size = V( FxId( f, F_SIZE ) ) * 0.01f;
		if( p.size <= 0.0f )
			continue;// Size 0 = brez vpliva, nic ne racunamo
		p.form             = Clampi( (int)( V( FxId( f, F_FORM ) ) + 0.5f ), 0, FORM_COUNT - 1 );
		p.rate             = kRateBeats[ Clampi( (int)( V( FxId( f, F_RATE ) ) + 0.5f ), 0, kRateCount - 1 ) ];
		p.phaseDeg         = V( FxId( f, F_PHASE ) );
		p.width            = V( FxId( f, F_WIDTH ) ) * 0.01f;
		p.dir              = Clampi( (int)( V( FxId( f, F_DIR ) ) + 0.5f ), 0, DIR_COUNT - 1 );
		p.seed             = Hash32( 0xA11CEu + (uint32_t)f );
		int n = 0;
		for( int g = 0; g < groupCount; ++g )
			if( V( FxMemberId( f, g ) ) > 0.5f )
				n += groupSize[ g ];
		int i = 0;
		for( int g = 0; g < groupCount; ++g )
		{
			if( V( FxMemberId( f, g ) ) <= 0.5f )
				continue;
			for( int k = 0; k < groupSize[ g ]; ++k, ++i )
				fxLevel[ groupFirst[ g ] + k ] *= FxLevel( p, beats, i, n );
		}
	}

	// ---- barvni FX: izbira in parametri
	int nc = 0;
	for( int g = 0; g < groupCount; ++g )
		if( V( ColMemberId( g ) ) > 0.5f )
			for( int k = 0; k < groupSize[ g ]; ++k )
				colIndex[ groupFirst[ g ] + k ] = nc++;
	const int colMode      = Clampi( (int)( V( ColId( C_MODE ) ) + 0.5f ), 0, COL_MODE_COUNT - 1 );
	const int palette      = Clampi( (int)( V( ColId( C_PALETTE ) ) + 0.5f ), 0, kPaletteCount - 1 );
	const double colT      = beats / kRateBeats[ Clampi( (int)( V( ColId( C_RATE ) ) + 0.5f ), 0, kRateCount - 1 ) ];
	const double colPhase  = (double)V( ColId( C_PHASE ) ) / 360.0;
	const float colSize    = V( ColId( C_SIZE ) ) * 0.01f;
	// lastni barvi palete A-B (RGB izbirnika, sRGB -> linearno -> OKLab), samo ce sta v uporabi
	Lab labCA, labCB;
	if( nc > 0 && palette == 0 )
	{
		labCA = LinearToOklab( SrgbToLinear( V( ColId( C_A_R ) ) ), SrgbToLinear( V( ColId( C_A_G ) ) ), SrgbToLinear( V( ColId( C_A_B ) ) ) );
		labCB = LinearToOklab( SrgbToLinear( V( ColId( C_B_R ) ) ), SrgbToLinear( V( ColId( C_B_G ) ) ), SrgbToLinear( V( ColId( C_B_B ) ) ) );
	}
	// splosna barva: vse skupine proti eni barvi (All Color Mix), mesano v OKLab
	const float allMix      = std::min( std::max( V( P_ALL_MIX ) * 0.01f, 0.0f ), 1.0f );
	const float allLin[ 3 ] = { SrgbToLinear( V( P_ALL_R ) ), SrgbToLinear( V( P_ALL_G ) ), SrgbToLinear( V( P_ALL_B ) ) };
	Lab labAll;
	if( allMix > 0.0f && allMix < 1.0f )
		labAll = LinearToOklab( allLin[ 0 ], allLin[ 1 ], allLin[ 2 ] );

	// ---- skupine: dimmer, barva, flash, glajenje (Fade) in izhod
	int count = 0;
	for( int g = 0; g < groupCount; ++g )
	{
		const float dim     = V( StripId( g, S_DIMMER ) ) * 0.01f;
		const bool flash    = V( FlashId( g ) ) > 0.5f;
		const float groupI  = base0 * ( flash ? 1.0f : dim * dim );
		const float hue     = V( StripId( g, S_HUE ) );
		const float sat     = V( StripId( g, S_SAT ) );
		const float bri     = SrgbToLinear( V( StripId( g, S_BRI ) ) );
		float rgbA[ 3 ];
		HsvToRgb( hue, sat, 1.0f, rgbA );
		for( int c = 0; c < 3; ++c )
			rgbA[ c ] = SrgbToLinear( rgbA[ c ] ) * bri;
		// osnovna barva skupine: lastna barva, pomesana s splosno (pri 100 % tocno splosna)
		float briEff = bri;
		if( allMix >= 1.0f )
		{
			rgbA[ 0 ] = allLin[ 0 ];
			rgbA[ 1 ] = allLin[ 1 ];
			rgbA[ 2 ] = allLin[ 2 ];
			briEff    = 1.0f;
		}
		else if( allMix > 0.0f )
		{
			OklabToLinear( MixLab( LinearToOklab( rgbA[ 0 ], rgbA[ 1 ], rgbA[ 2 ] ), labAll, allMix ), rgbA );
			briEff = bri + ( 1.0f - bri ) * allMix;
		}

		// barvne postaje za to skupino, samo ce je v barvnem FX. A-B = Color A -> Color B;
		// svetlost osnovne barve velja za vse palete (homogeno v OKLab: Lab * cbrt(k)).
		Lab labA, stops[ kPaletteMaxStop ];
		int m = 0;
		if( V( ColMemberId( g ) ) > 0.5f && nc > 0 )
		{
			labA = LinearToOklab( rgbA[ 0 ], rgbA[ 1 ], rgbA[ 2 ] );
			// vse palete (tudi A-B) dobijo svetlost osnovne barve: Bri skupine deluje vedno enako
			const float sa = std::cbrt( briEff );
			m              = palette == 0 ? 2 : kPalettes[ palette ].count;
			for( int s = 0; s < m; ++s )
			{
				stops[ s ] = palette == 0 ? ( s == 0 ? labCA : labCB ) : paletteLab[ palette ][ s ];
				stops[ s ].L *= sa;
				stops[ s ].a *= sa;
				stops[ s ].b *= sa;
			}
		}

		for( int k = 0; k < groupSize[ g ]; ++k )
		{
			const int layer   = groupFirst[ g ] + k;
			const float inten = groupI * ( flash ? 1.0f : fxLevel[ layer ] );
			float rgb[ 3 ]    = { rgbA[ 0 ], rgbA[ 1 ], rgbA[ 2 ] };
			if( m > 0 && colIndex[ layer ] >= 0 )
			{
				const Lab fxc = PaletteColor( stops, m, colMode, colT, colIndex[ layer ], colPhase );
				OklabToLinear( MixLab( labA, fxc, colSize ), rgb );
			}
			// Fade: skupen korak za R, G in B (barva ostane), konec v koncnem casu (~4.6 x Fade),
			// zato se slika ustali in predpomnilnik spet velja
			float* s              = smoothGain + layer * 3;
			const float target[ 3 ] = { inten * rgb[ 0 ], inten * rgb[ 1 ], inten * rgb[ 2 ] };
			FadeStep( s, target, fadeRef[ layer ], attack, release );
			const float sum = s[ 0 ] + s[ 1 ] + s[ 2 ];
			if( layer >= uploadedLayers || sum < 1e-6f || count >= kMaxLayers )
				continue;// ugasnjenih in se nenalozenih passov ne vzorcimo; nikoli vec kot uLights[64]
			float* L = lightsData + count * 4;
			L[ 0 ]   = s[ 0 ];
			L[ 1 ]   = s[ 1 ];
			L[ 2 ]   = s[ 2 ];
			L[ 3 ]   = (float)layer;
			++count;
		}
	}
	return count;
}

// Pretapljanje scen: napredek po casu Scene Fade, krivulja smoothstep. Stara scena dobi utez (1 - t),
// nova (lightsData) t. Pri enaki postavitvi so luci stare scene zive (iste kot nove, FX tece naprej),
// sicer zamrznjene ob zamenjavi. Vrne stevilo luci stare scene ali -1, ko je pretapljanje koncano.
int LightPassMixer::BuildPrevLights( double dt, int count )
{
	const float dur = std::max( V( P_SCENE_FADE ), kFadeOff );// Scene Fade na 0 med pretapljanjem = takoj konec
	sceneMix        = std::min( sceneMix + (float)( dt / dur ), 1.0f );
	if( sceneMix >= 1.0f )
		return -1;
	const float t = sceneMix * sceneMix * ( 3.0f - 2.0f * sceneMix );
	const float w = 1.0f - t;
	int n         = 0;
	if( prevLive )
	{
		// samo sloji, ki so na GPU (stara scena se morda ni bila v celoti nalozena)
		const int prevUploaded = prevScene->uploaded.load( std::memory_order_relaxed );
		for( int i = 0; i < count; ++i )
		{
			const float* L = lightsData + i * 4;
			if( (int)L[ 3 ] >= prevUploaded )
				continue;
			float* P = prevData + n * 4;
			P[ 0 ]   = L[ 0 ] * w;
			P[ 1 ]   = L[ 1 ] * w;
			P[ 2 ]   = L[ 2 ] * w;
			P[ 3 ]   = L[ 3 ];
			++n;
		}
	}
	else
	{
		for( int i = 0; i < prevFrozen; ++i, ++n )
		{
			const float* L = prevFrozenLights + i * 4;
			float* P       = prevData + i * 4;
			P[ 0 ]         = L[ 0 ] * w;
			P[ 1 ]         = L[ 1 ] * w;
			P[ 2 ]         = L[ 2 ] * w;
			P[ 3 ]         = L[ 3 ];
		}
	}
	for( int i = 0; i < count; ++i )
	{
		float* L = lightsData + i * 4;
		L[ 0 ] *= t;
		L[ 1 ] *= t;
		L[ 2 ] *= t;
	}
	return n;
}

FFResult LightPassMixer::ProcessOpenGL( ProcessOpenGLStruct* pGL )
{
	if( sceneDirty.load( std::memory_order_relaxed ) )
		BeginLoad();// hladno, samo ob menjavi scene
	if( nextScene || ( scene && !announcedReady ) )
		PumpScene();
	UpdateModeRows();// hladno: ena primerjava, vidnost se spremeni samo ob menjavi palete
	if( !program )
		return FF_FAIL;

	const auto now      = std::chrono::steady_clock::now();
	const double nowSec = std::chrono::duration< double >( now.time_since_epoch() ).count();
	const double gap    = haveLastFrame ? std::chrono::duration< double >( now - lastFrame ).count() : 0.0;
	// dt za fade: ob dolgi vrzeli (klip ni risal) najvec 0.5 s, da se fade ne zakljuci v enem skoku
	double dt     = haveLastFrame ? gap : 0.0;
	dt            = dt < 0.0 ? 0.0 : ( dt > 0.5 ? 0.5 : dt );
	lastFrame     = now;
	haveLastFrame = true;

	beats               = BeatClock::Update( nowSec, bpm, barPhase, beatInfoSeen.load( std::memory_order_relaxed ) );
	float clockBpm = 0.0f, rawBpm = 0.0f, rawPhase = 0.0f;
	const int clockMode = BeatClock::TakeModeChange( nowSec, clockBpm, rawBpm, rawPhase );
	if( clockMode >= 0 )
		ReportClockMode( clockMode, clockBpm, rawBpm, rawPhase );// hladno: samo ob spremembi nacina ure
	const int uploaded  = scene ? scene->uploaded.load( std::memory_order_relaxed ) : 0;
	// Scene po pasovih (sloj nad 8 MiB, npr. 1920x1200, 2K DCI, 4K): teksturo vezemo sele, ko je na GPU vsaj en sloj, prej nima
	// pomnilnika in Applov gonilnik bi jo ob izrisu nadomestil z "zero texture" (prvi frame nalaganja
	// 4K scene ~10 ms zastoja). Brez sloja se itak nic ne vzorci (count 0), slika je enaka. Sloji do 8 MiB (do 1080p)
	// ostane kot prej (takoj vezana): sicer gonilnik obcasno poveca svoj bazen za ~2.3 MB.
	const GLuint tex    = scene && ( uploaded > 0 || !scene->banded ) ? scene->tex : 0;
	// Tekstura scene, ki se nalaga (nova scena ali prvo nalaganje pred prvim celim slojem): ko je na
	// GPU prvi pas, jo vezemo na enoto 1, ki je izris ne vzorci. Applov GL na Metalu teksturo ustvari
	// sele ob prvem izrisu, ki jo uporablja, in takrat prenese vse ze nalozene pasove (4K scena:
	// 20-60 ms zastoja). Tako se to zgodi ob prvem pasu, med nalaganjem, ne ob menjavi scene.
	// Samo scene po pasovih; sloj do 8 MiB gre na GPU v enem klicu, kot prej.
	const lpm::SharedScene* loading = nextScene ? nextScene : ( scene && uploaded == 0 ? scene : nullptr );
	warmTex = loading && loading->banded && loading->uploadedChunks.load( std::memory_order_relaxed ) > 0 ? loading->tex : 0;
	const int count     = BuildLights( dt, uploaded );
	int prevCount       = 0;
	if( prevScene )
	{
		prevCount = BuildPrevLights( dt, count );
		if( prevCount < 0 )
		{
			EndSceneFade();// hladno, enkrat na menjavo scene
			prevCount = 0;
		}
	}
	const int soft     = V( OutId( O_TONEMAP ) ) > 0.5f ? 1 : 0;
	const float dither = V( OutId( O_DITHER ) ) > 0.5f ? 1.0f / 255.0f : 0.0f;
	// Animiran loop: samo s predvajalnikom (Loop vklopljen in .lanim ob paketu) in prizganim animiranim slojem;
	// sicer animFrame -1 in vse spodaj je enako kot v4.1 (slicica loopa je del kljuca predpomnilnika)
	const int animLit = loopKnown ? SplitAnim( count ) : 0;
	UpdateLoop( nowSec, animLit );
	int animFrame   = -1;
	bool animRepeat = false;
	GLuint atlasY = 0, atlasC = 0;
	if( loopLive && animLit > 0 )
		animFrame = AnimFrame( nowSec, gap, atlasY, atlasC, animRepeat );
	if( loopKnown )
	{
		g_statLoopFrame.store( animFrame, std::memory_order_relaxed );
		if( animFrame < 0 )
			g_statLoopWant.store( -1, std::memory_order_relaxed );
	}

	// med pretapljanjem se slika spreminja vsak frame: brez predpomnilnika. Prav tako ne med prvim
	// nalaganjem scene po pasovih, ko ni nobene prizgane luci na GPU (count 0: se noben cel sloj ali vse
	// ugasnjene): ker taka tekstura ni vezana (zgoraj), bi bili ti frame-i "mirni" pogosteje kot prej
	// in bi tudi dinamicen look po nakljucju casa diska zasedel predpomnilnik (4 B/piksel)
	const bool loadingBlack = scene && scene->banded && !announcedReady && count == 0;
	const bool lightsSame = !prevScene && !loadingBlack && count == lastCount && soft == lastSoft && dither == lastDither && tex == lastTex &&
							std::memcmp( lightsData, lastLights, sizeof( float ) * 4 * (size_t)count ) == 0;
	const bool same       = lightsSame && animFrame == lastAnimFrame;
	// Nova slicica loopa pri mirnih lucih, ki bo vidna tudi naslednji izhodni frame (gostitelj hitrejsi od loopa,
	// npr. 60 fps pri 30 fps loopu): narisemo jo naravnost v predpomnilnik, naslednji frame je samo kopija
	const bool animToCache = !same && lightsSame && animFrame >= 0 && animRepeat;
	// toplo: samo primerjave; GL stanje hosta bere samo, ce bi dvoprehodno prislo v postev. Animiran izris gre
	// dvoprehodno, ko je izhod vsaj 1,5-krat vecji od paketa (krivulja na tekslih paketa, nato ena povecava); ce stanje
	// gostitelja (blend, scissor, maska) ali vmesna tekstura tega ne dopusca, enoprehodno (krivulja na interpoliranem
	// DC: na ostrih robovih rahlo drugacna slika, glej README)
	OutputTarget out;
	twoPassNow = UpdateMixTarget( !same || !cacheValid || animToCache, count, same ? 0 : prevCount, nowSec, out, animFrame >= 0 && animSumProgram != 0 );
	if( animToCache )
	{
		lastAnimFrame = animFrame;
		cacheValid    = false;// spodaj: izris v predpomnilnik in kopija
	}
	else if( !same )
	{
		// Luci se spreminjajo: risemo naravnost v hostov FBO, predpomnilnik ni vec veljaven
		std::memcpy( lastLights, lightsData, sizeof( float ) * 4 * (size_t)count );
		lastCount     = count;
		lastSoft      = soft;
		lastDither    = dither;
		lastTex       = tex;
		lastAnimFrame = animFrame;
		cacheValid    = false;
		DrawScene( count, prevCount, soft, dither, out, animFrame, atlasY, atlasC );
		return FF_SUCCESS;
	}

	const GLint vx = (GLint)currentViewport.x, vy = (GLint)currentViewport.y;
	if( !cacheValid )
	{
		// Prvi miren frame: enkrat zmesamo v predpomnilnik
		if( !EnsureCache() )
		{
			glBindFramebuffer( GL_FRAMEBUFFER, pGL->HostFBO );
			OutputTarget host = out;
			host.fbo          = pGL->HostFBO;// kot zgoraj: izris gre v hostov FBO
			DrawScene( count, 0, soft, dither, host, animFrame, atlasY, atlasC );
			return FF_SUCCESS;
		}
		glBindFramebuffer( GL_FRAMEBUFFER, cacheFbo );
		glViewport( 0, 0, cacheW, cacheH );
		OutputTarget cache;
		cache.fbo     = cacheFbo;
		cache.w       = cacheW;
		cache.h       = cacheH;
		DrawScene( count, 0, soft, dither, cache, animFrame, atlasY, atlasC, (float)vx, (float)vy );
		glBindFramebuffer( GL_FRAMEBUFFER, pGL->HostFBO );
		glViewport( vx, vy, (GLsizei)currentViewport.width, (GLsizei)currentViewport.height );
		cacheValid = true;
	}
	// Miren frame: samo kopija zadnje slike
	// (med nalaganjem scene po pasovih z vezano teksturo te scene na enoti 1, glej warmTex)
	glUseProgram( warmTex ? copyWarmProgram : copyProgram );
	glUniform2i( warmTex ? locCopyWarmOffset : locCopyOffset, vx, vy );
	if( warmTex )
	{
		glActiveTexture( GL_TEXTURE1 );
		glBindTexture( GL_TEXTURE_2D_ARRAY, warmTex );
		glActiveTexture( GL_TEXTURE0 );
	}
	glBindTexture( GL_TEXTURE_2D, cacheTex );
	glBindVertexArray( vao );
	glDrawArrays( GL_TRIANGLES, 0, 3 );
	glBindVertexArray( 0 );
	glBindTexture( GL_TEXTURE_2D, 0 );
	if( warmTex )
	{
		glActiveTexture( GL_TEXTURE1 );
		glBindTexture( GL_TEXTURE_2D_ARRAY, 0 );
		glActiveTexture( GL_TEXTURE0 );
	}
	glUseProgram( 0 );
	return FF_SUCCESS;
}

void LightPassMixer::DrawPasses( int count, int prevCount, int soft, float dither, const OutputTarget& out, float offX, float offY )
{
	// Dvoprehodno (UpdateMixTarget) samo, ce je vmesna tekstura v velikosti te scene in je stara scena med
	// pretapljanjem enako velika (ista mreza tekslov)
	const bool twoPass = twoPassNow && mix && scene && lastTex == scene->tex && mix->w == scene->width &&
						 mix->h == scene->height && ( prevCount == 0 || ( prevScene->width == mix->w && prevScene->height == mix->h ) );
	if( twoPass )
	{
		glBindFramebuffer( GL_DRAW_FRAMEBUFFER, mix->fbo );
		glViewport( 0, 0, mix->w, mix->h );// 1. prehod prepise vso vmesno teksturo
		glUseProgram( sumProgram );
		if( count > 0 )
			glUniform4fv( locSumLights, count, lightsData );
		if( prevCount > 0 )
			glUniform4fv( locSumPrevLights, prevCount, prevData );
		glUniform1i( locSumCount, count );
		glUniform1i( locSumPrevCount, prevCount );
	}
	else
		glUseProgram( program );
	// enota 1 ima vedno veljavno teksturo (gonilnik sicer opozarja): stara scena med pretapljanjem,
	// sicer scena, ki se nalaga (warmTex, se ne vzorci), ali trenutna
	glActiveTexture( GL_TEXTURE1 );
	glBindTexture( GL_TEXTURE_2D_ARRAY, prevCount > 0 ? prevScene->tex : ( warmTex ? warmTex : lastTex ) );
	glActiveTexture( GL_TEXTURE0 );
	glBindTexture( GL_TEXTURE_2D_ARRAY, lastTex );
	if( !twoPass )
	{
		if( count > 0 )
			glUniform4fv( locLights, count, lightsData );
		if( prevCount > 0 )
			glUniform4fv( locPrevLights, prevCount, prevData );
		glUniform1i( locCount, count );
		glUniform1i( locPrevCount, prevCount );
		glUniform1i( locSoft, soft );
		glUniform1f( locDither, dither );
		glUniform2f( locFragOffset, offX, offY );
	}
	glBindVertexArray( vao );
	glDrawArrays( GL_TRIANGLES, 0, 3 );
	if( twoPass )
	{
		// 2. prehod: nazaj v cilj (hostov FBO ali predpomnilnik), vsota se poveca enkrat
		glBindTexture( GL_TEXTURE_2D_ARRAY, 0 );
		glActiveTexture( GL_TEXTURE1 );
		glBindTexture( GL_TEXTURE_2D_ARRAY, 0 );
		glActiveTexture( GL_TEXTURE0 );
		glBindFramebuffer( GL_DRAW_FRAMEBUFFER, out.fbo );
		glViewport( out.x, out.y, out.w, out.h );
		glUseProgram( upProgram );
		glUniform1i( locUpSoft, soft );
		glUniform1f( locUpDither, dither );
		glUniform2f( locUpFragOffset, offX, offY );
		glBindTexture( GL_TEXTURE_2D, mix->tex );
		glDrawArrays( GL_TRIANGLES, 0, 3 );
		glBindTexture( GL_TEXTURE_2D, 0 );
		++g_statTwoPass;
	}
	// Pustimo privzeto stanje, kot zahteva FFGL (aktivna enota 0)
	glBindVertexArray( 0 );
	glActiveTexture( GL_TEXTURE1 );
	glBindTexture( GL_TEXTURE_2D_ARRAY, 0 );
	glActiveTexture( GL_TEXTURE0 );
	glBindTexture( GL_TEXTURE_2D_ARRAY, 0 );
	glUseProgram( 0 );
}
// Animiran sloj ali ne: prizgane luci (lightsData, vrstni red ohranjen) razdeli na animirane in ostale
int LightPassMixer::SplitAnim( int count )
{
	animCount   = 0;
	staticCount = 0;
	for( int i = 0; i < count; ++i )
	{
		const float* L = lightsData + i * 4;
		float* d       = layerAnim[ (int)L[ 3 ] ] ? animData + 4 * animCount++ : staticData + 4 * staticCount++;
		d[ 0 ]         = L[ 0 ];
		d[ 1 ]         = L[ 1 ];
		d[ 2 ]         = L[ 2 ];
		d[ 3 ]         = L[ 3 ];
	}
	return animCount;
}

// Prosti tek: slicica = cas od zacetka x fps (po modulu); naslednja = ob naslednjem izhodnem frame-u (cas tega
// frame-a kot ocena), da jo nit dekodira vnaprej. Vrne prikazano slicico ali -1 (se nobene: staticen izris).
int LightPassMixer::AnimFrame( double nowSec, double frameDt, GLuint& texY, GLuint& texC, bool& repeats )
{
	LoopShare* sh            = loopShare;
	lpm::LoopPlayer* loop    = sh->player;
	const lpm::LanimInfo& li = loop->Info();
	const int forced         = g_testLoopFrame.load( std::memory_order_relaxed );
	int frame = 0, next = 0;
	if( forced >= 0 )
		frame = next = forced % li.frames;
	else
	{
		// en izracun na izhodni frame za vse instance scene z istim nacinom (iste zahteve, ena napoved naslednje)
		const int mode       = Clampi( (int)( V( OutId( O_LOOP_SYNC ) ) + 0.5f ), 0, kLoopSyncCount - 1 );
		LoopShare::Clock& c  = sh->clock[ mode ];
		if( c.stamp < 0.0 || nowSec - c.stamp > kLoopSameFrameSec || nowSec < c.stamp )
		{
			const double step = c.stamp >= 0.0 && nowSec > c.stamp ? nowSec - c.stamp : frameDt;
			const double dt   = std::min( std::max( step, 1.0 / 240.0 ), 0.1 );// trajanje izhodnega frame-a (ocena)
			if( mode == 0 )
			{
				// prosti tek: cas od zacetka x fps
				const double t = std::max( nowSec - sh->start, 0.0 ) * li.fps;
				c.frame        = (int)std::fmod( t, (double)li.frames );
				c.next         = (int)std::fmod( t + dt * li.fps, (double)li.frames );
			}
			else
			{
				// takt: polozaj v loopu = del udarcev skupne ure (vse instance in klipi na isti slicici); skok faze
				// takta je takojsen skok na pravo slicico (vsaka slicica je I). Zacetek loopa je poravnan na stevec
				// taktov ure (od zagona ure), ne na stevilko takta v pesmi. Naslednja: hitrost ure x trajanje frame-a.
				const double L = kLoopSyncBeats[ mode ];
				if( c.stamp >= 0.0 && step >= 1.0 / 240.0 && step <= 0.1 )
				{
					const double r = ( beats - c.stampBeats ) / step;
					if( r > 0.0 && r < 40.0 )
						c.rate = r;
				}
				const double u  = beats / L;
				const double un = ( beats + c.rate * dt ) / L;
				// +1e-4 slicice: tocno deljivi primeri (npr. 120 BPM, 1 beat, 60 fps) ne skacejo zaradi zaokrozevanja
				c.frame = ( (int)( ( u - std::floor( u ) ) * li.frames + 1e-4 ) ) % li.frames;
				c.next  = ( (int)( ( un - std::floor( un ) ) * li.frames + 1e-4 ) ) % li.frames;
			}
			c.stamp      = nowSec;
			c.stampBeats = beats;
		}
		frame = c.frame;
		next  = c.next;
	}
	sh->lastUse = nowSec;
	g_statLoopWant.store( frame, std::memory_order_relaxed );
	int shown   = -1;
	if( !loop->Acquire( frame, next, texY, texC, shown ) )
		return -1;
	repeats = next == frame && shown == frame;
	return shown;
}

void LightPassMixer::DrawScene( int count, int prevCount, int soft, float dither, const OutputTarget& out, int animFrame, GLuint texY,
								GLuint texC, float offX, float offY )
{
	if( animFrame >= 0 )
		DrawAnimPasses( prevCount, soft, dither, texY, texC, out, offX, offY );
	else
		DrawPasses( count, prevCount, soft, dither, out, offX, offY );
}

void LightPassMixer::SetAnimUniforms( GLuint prog, int prevCount, int soft, float dither, float offX, float offY )
{
	// lokacije so v obeh programih enake po imenu; animProgram ima svoje predpomnjene, animSumProgram jih ne potrebuje
	const bool sum = prog == animSumProgram;
	glUseProgram( prog );
	if( animCount > 0 )
		glUniform4fv( sum ? locSumAnimLights : locAnimLights, animCount, animData );
	if( staticCount > 0 )
		glUniform4fv( sum ? locSumAnimStatic : locAnimStatic, staticCount, staticData );
	if( prevCount > 0 )
		glUniform4fv( sum ? locSumAnimPrevLights : locAnimPrevLights, prevCount, prevData );
	glUniform1i( sum ? locSumAnimCount : locAnimCount, animCount );
	glUniform1i( sum ? locSumAnimStaticCount : locAnimStaticCount, staticCount );
	glUniform1i( sum ? locSumAnimPrevCount : locAnimPrevCount, prevCount );
	if( !sum )
	{
		glUniform1i( locAnimSoft, soft );
		glUniform1f( locAnimDither, dither );
		glUniform2f( locAnimFragOffset, offX, offY );
	}
}

// Animiran izris: enoprehodno v trenutni FBO in viewport, ali (izhod vecji od paketa, twoPassNow) vsota v vmesno
// teksturo v locljivosti paketa in 2. prehod (povecava, tonemap, dither) v cilj out
void LightPassMixer::DrawAnimPasses( int prevCount, int soft, float dither, GLuint texY, GLuint texC, const OutputTarget& out, float offX, float offY )
{
	const bool twoPass = twoPassNow && animSumProgram && mix && scene && lastTex == scene->tex && mix->w == scene->width &&
						 mix->h == scene->height && ( prevCount == 0 || ( prevScene->width == mix->w && prevScene->height == mix->h ) );
	if( twoPass )
	{
		glBindFramebuffer( GL_DRAW_FRAMEBUFFER, mix->fbo );
		glViewport( 0, 0, mix->w, mix->h );// 1. prehod prepise vso vmesno teksturo
	}
	SetAnimUniforms( twoPass ? animSumProgram : animProgram, prevCount, soft, dither, offX, offY );
	glActiveTexture( GL_TEXTURE3 );
	glBindTexture( GL_TEXTURE_RECTANGLE, texC );
	glActiveTexture( GL_TEXTURE2 );
	glBindTexture( GL_TEXTURE_RECTANGLE, texY );
	// enota 1 ima vedno veljavno teksturo (kot DrawPasses): stara scena, scena, ki se nalaga, ali trenutna
	glActiveTexture( GL_TEXTURE1 );
	glBindTexture( GL_TEXTURE_2D_ARRAY, prevCount > 0 ? prevScene->tex : ( warmTex ? warmTex : lastTex ) );
	glActiveTexture( GL_TEXTURE0 );
	glBindTexture( GL_TEXTURE_2D_ARRAY, lastTex );
	glBindVertexArray( vao );
	glDrawArrays( GL_TRIANGLES, 0, 3 );
	glActiveTexture( GL_TEXTURE3 );
	glBindTexture( GL_TEXTURE_RECTANGLE, 0 );
	glActiveTexture( GL_TEXTURE2 );
	glBindTexture( GL_TEXTURE_RECTANGLE, 0 );
	glActiveTexture( GL_TEXTURE1 );
	glBindTexture( GL_TEXTURE_2D_ARRAY, 0 );
	glActiveTexture( GL_TEXTURE0 );
	glBindTexture( GL_TEXTURE_2D_ARRAY, 0 );
	if( twoPass )
	{
		// 2. prehod: nazaj v cilj (hostov FBO ali predpomnilnik), vsota se poveca enkrat (kot DrawPasses)
		glBindFramebuffer( GL_DRAW_FRAMEBUFFER, out.fbo );
		glViewport( out.x, out.y, out.w, out.h );
		glUseProgram( upProgram );
		glUniform1i( locUpSoft, soft );
		glUniform1f( locUpDither, dither );
		glUniform2f( locUpFragOffset, offX, offY );
		glBindTexture( GL_TEXTURE_2D, mix->tex );
		glDrawArrays( GL_TRIANGLES, 0, 3 );
		glBindTexture( GL_TEXTURE_2D, 0 );
		++g_statTwoPass;
	}
	// privzeto stanje, kot zahteva FFGL
	glBindVertexArray( 0 );
	glUseProgram( 0 );
}
// PERF-HOT-END

// ------------------------------------------------------------------ animiran loop (hladno)

// Vsak frame: ena primerjava, ko ni nicesar za narediti (staticen paket ali Loop izklopljen). Instanca se
// prikljuci deljenemu predvajalniku scene, ko je scena v celoti na GPU in je ob njej .lanim; napaka ostane do nove
// scene ali vklopa. Seja dekoderja nastane sele ob prvi zahtevi (prizgan animiran sloj). Mirovanje glej LoopShare.
// Ob menjavi scene se instanca takoj odklopi: med pretapljanjem (Scene Fade) je stara scena staticna (casovno
// povprecje), nova zacne animacijo, ko je njen predvajalnik pripravljen.
void LightPassMixer::UpdateLoop( double nowSec, int animLit )
{
	const bool on = V( P_LOOP ) > 0.5f && scene && scene->Ready();
	if( !on )
	{
		if( loopShare || loopScene )
		{
			StopLoop();
			loopScene  = nullptr;
			loopKnown  = false;
			loopFailed = false;
			std::fill( layerAnim, layerAnim + kMaxLayers, (unsigned char)0 );
		}
		return;
	}
	if( scene != loopScene || scene->sig != loopSceneSig )
	{
		StopLoop();
		loopScene    = scene;
		loopSceneSig = scene->sig;
		loopKnown    = false;
		loopFailed   = false;
		std::fill( layerAnim, layerAnim + kMaxLayers, (unsigned char)0 );
		StartLoop();
		return;
	}
	if( loopFailed || !loopShare )
		return;
	// Vsak frame en kratek nezasedeni zaklep (stanje deljenega predvajalnika); pregled mirovanja s CGL poizvedbo
	// in sprehodom po registru najvec vsakih kLoopSweepSec na instanco. Mirovanje se zato zgodi do 0,5 s kasneje.
	std::unique_lock< std::mutex > lock( g_loopMutex );
	if( nowSec - loopSweepAt >= kLoopSweepSec || nowSec < loopSweepAt )
	{
		loopSweepAt = nowSec;
		// mirovanje: predvajalniki scen te skupine kontekstov, ki jih kLoopIdleSec nobena instanca ni animirano risala
		void* group = (void*)CGLGetShareGroup( CGLGetCurrentContext() );
		for( auto& s : g_loopShares )
			if( s->player && s->preparing == 0 && s->start >= 0.0 && s->scene->shareGroup == group &&
				nowSec - s->lastUse > kLoopIdleSec && s->player->GetState() == lpm::LoopPlayer::RUNNING )
			{
				lpm::LoopPlayer::Dispose( s->player );// GL viri takoj (isti share group), nit in seja v niti za pospravljanje
				s->player = nullptr;
				for( LoopShare::Clock& c : s->clock )
					c.stamp = -1.0;
			}
	}
	LoopShare* sh = loopShare;
	if( !sh->player )
	{
		loopLive = false;
		if( animLit > 0 )
		{
			// zbujenje: nov predvajalnik (vezava paketa je zapomnjena, do prve slicice nekaj 10 ms statike)
			sh->player = new lpm::LoopPlayer();
			sh->player->Start( sh->lanim, scene->path, scene->file.Info() );
			++sh->gen;
			sh->lastUse = nowSec;
		}
		return;
	}
	lpm::LoopPlayer* loop = sh->player;
	// napaka kadar koli (tudi med predvajanjem: dekoder, izgubljena seja, vezava v GL): ena vrstica v log na
	// sceno, viri se sprostijo (zadnja instanca), scena ostane staticna do nove scene ali ponovnega vklopa Loop
	const int st = loop->GetState();
	if( st == lpm::LoopPlayer::FAILED )
	{
		if( !sh->failLogged )
			FFGLLog::LogToHost( ( "Planet6 LightPassMixer: loop for " + scene->path + " disabled, drawing the static scene: " + loop->Error() ).c_str() );
		sh->failLogged = true;
		lock.unlock();
		StopLoop();
		loopFailed = true;
		return;
	}
	if( animLit > 0 && loopLive )
		sh->lastUse = nowSec;
	if( loopLive && loopGen == sh->gen )
		return;
	loopLive = false;
	if( st != lpm::LoopPlayer::RUNNING )
		return;
	// LoopReady prevaja shaderje: brez zaklepa. Predvajalnik ostane: ta instanca drzi ref (StopLoop drugih ga ne
	// odstrani), preparing pa mirovanju iz drugih instanc prepove, da ga sprosti (ne glede na trajanje prevajanja).
	// Varovalo (RAII): preparing se zmanjsa pod zaklepom tudi, ce LoopReady vrze izjemo
	struct Preparing
	{
		LoopShare* sh;
		std::unique_lock< std::mutex >& lock;
		Preparing( LoopShare* s, std::unique_lock< std::mutex >& l ) : sh( s ), lock( l )
		{
			++sh->preparing;
			lock.unlock();
		}
		~Preparing()
		{
			if( !lock.owns_lock() )
				lock.lock();
			--sh->preparing;
		}
	};
	const int gen = sh->gen;
	bool ready    = false;
	std::string why;
	{
		Preparing guard( sh, lock );
		ready = LoopReady( why );
	}
	if( !ready )
	{
		FFGLLog::LogToHost( ( "Planet6 LightPassMixer: loop for " + scene->path + " disabled, drawing the static scene: " + why ).c_str() );
		lock.unlock();
		StopLoop();
		loopFailed = true;
		return;
	}
	if( sh->player != loop || sh->gen != gen )
		return;// samo obramba, danes nedosegljivo (preparing in ref drzita predvajalnik): ce bi se zamenjal,
			   // loopLive ostane false in naslednji frame LoopReady znova zapise tabele za novi predvajalnik
	loopLive  = true;
	loopKnown = true;
	loopGen   = gen;
	if( sh->start < 0.0 )
		sh->start = nowSec;// skupna ura vseh instanc te scene (ostane tudi cez mirovanje)
	sh->lastUse = nowSec;
	if( sh->announced )
		return;
	sh->announced = true;
	int animated  = 0;
	for( int l = 0; l < kMaxLayers; ++l )
		animated += layerAnim[ l ] ? 1 : 0;
	const lpm::LanimInfo& li = loop->Info();
	FFGLLog::LogToHost( ( "Planet6 LightPassMixer: loop ready for " + scene->path + ": " + std::to_string( li.frames ) + " frames at " +
						  std::to_string( li.fps ) + " fps, " + std::to_string( animated ) + " animated passes, " + li.profile + " (" +
						  std::to_string( li.chroma ) + ")" )
							.c_str() );
}

lpm::LoopPlayer* LightPassMixer::LoopP() const
{
	return loopShare ? loopShare->player : nullptr;
}

// .lanim ob paketu (isto ime, druga koncnica)? Brez njega nic (staticen paket). Prikljucitev na deljen predvajalnik
// scene ali nov (nit preveri vezavo; seja nastane ob prvi zahtevi).
void LightPassMixer::StartLoop()
{
	const std::string& lp = scene->path;
	std::string base      = lp;
	if( base.size() > 6 )
	{
		std::string ext = base.substr( base.size() - 6 );
		for( char& c : ext )
			c = (char)std::tolower( (unsigned char)c );
		if( ext == ".lpack" )
			base.resize( base.size() - 6 );
	}
	const std::string la = base + ".lanim";
	struct stat st;
	if( ::stat( la.c_str(), &st ) != 0 || !S_ISREG( st.st_mode ) )
		return;
	std::lock_guard< std::mutex > lock( g_loopMutex );
	for( auto& sh : g_loopShares )
		if( sh->scene == scene && sh->sig == scene->sig && !( sh->player && sh->player->GetState() == lpm::LoopPlayer::FAILED ) )
		{
			++sh->refs;
			loopShare = sh.get();
			return;
		}
	std::unique_ptr< LoopShare > sh( new LoopShare() );
	sh->scene  = scene;
	sh->sig    = scene->sig;
	sh->lanim  = la;
	sh->player = new lpm::LoopPlayer();
	sh->refs   = 1;
	sh->player->Start( la, lp, scene->file.Info() );
	loopShare = sh.get();
	g_loopShares.push_back( std::move( sh ) );
}

void LightPassMixer::StopLoop()
{
	if( loopShare )
	{
		std::lock_guard< std::mutex > lock( g_loopMutex );
		if( --loopShare->refs <= 0 )
		{
			lpm::LoopPlayer::Dispose( loopShare->player );// GL viri takoj, nit in seja v niti za pospravljanje
			for( size_t i = 0; i < g_loopShares.size(); ++i )
				if( g_loopShares[ i ].get() == loopShare )
				{
					g_loopShares.erase( g_loopShares.begin() + (long)i );
					break;
				}
		}
		loopShare = nullptr;
		g_statLoopFrame.store( -1, std::memory_order_relaxed );
		g_statLoopWant.store( -1, std::memory_order_relaxed );
	}
	loopLive    = false;
	loopGen     = -1;
	animCount   = 0;
	staticCount = 0;
}

// Tabele za animProgram (enkrat na .lanim): po indeksu sloja paketa krivulja in razpon pravokotnikov, pravokotniki
// (core in ratio zaporedno po slojih). animProgram se prevede ob prvem .lanim (staticna instanca ga nima).
bool LightPassMixer::LoopReady( std::string& why )
{
	const lpm::LanimInfo& li = LoopP()->Info();
	const lpm::LpackInfo& pi = scene->file.Info();
	if( li.lpackWidth != scene->width || li.lpackHeight != scene->height || (int)pi.layers.size() != scene->layers )
	{
		why = "does not match the loaded scene";
		return false;
	}
	std::vector< float > curve( kMaxLayers * 4, 0.0f ), ratio( kMaxLayers * 4, 0.0f );
	std::vector< float > box, xf, off;
	int n = 0;
	std::fill( layerAnim, layerAnim + kMaxLayers, (unsigned char)0 );
	for( int l = 0; l < (int)pi.layers.size() && l < kMaxLayers; ++l )
		for( int kind = lpm::LANIM_CORE; kind <= lpm::LANIM_RATIO; ++kind )
		{
			const int first = n;
			float emax = 0.0f, peak = 0.0f;
			for( const lpm::LanimEntry& e : li.entries )
			{
				if( e.kind != kind || e.layer != pi.layers[ (size_t)l ] )
					continue;
				const float b[ 4 ] = { (float)e.rx - 1.0f, (float)e.ry - 1.0f, (float)( e.rx + e.rw ) + 1.0f, (float)( e.ry + e.rh ) + 1.0f };
				const float x[ 4 ] = { (float)e.ox, (float)e.oy, e.scale, 0.0f };
				const float o[ 4 ] = { (float)( e.ax - e.rx ), (float)( e.ay - e.ry ), 0.0f, 0.0f };
				box.insert( box.end(), b, b + 4 );
				xf.insert( xf.end(), x, x + 4 );
				off.insert( off.end(), o, o + 4 );
				emax = e.emax;
				peak = e.peak;
				++n;
			}
			if( n == first )
				continue;
			float* d = ( kind == lpm::LANIM_CORE ? curve.data() : ratio.data() ) + l * 4;
			if( kind == lpm::LANIM_CORE )
			{
				d[ 0 ] = emax;
				d[ 1 ] = peak;
				d[ 2 ] = (float)first;
				d[ 3 ] = (float)( n - first );
				layerAnim[ l ] = 1;
			}
			else
			{
				d[ 0 ] = emax;// vmax
				d[ 1 ] = (float)first;
				d[ 2 ] = (float)( n - first );
			}
		}
	if( n == 0 || n > 128 )
	{
		why = "no animated pass of this scene in the .lanim";
		return false;
	}
	if( !animProgram )
	{
		animProgram = LinkProgram( kVertexShader, kAnimFragmentShader, 3 );
		if( !animProgram )
		{
			why = "animation shader failed (see the shader error above)";
			return false;
		}
		locAnimLights      = glGetUniformLocation( animProgram, "uAnimLights" );
		locAnimCount       = glGetUniformLocation( animProgram, "uAnimCount" );
		locAnimStatic      = glGetUniformLocation( animProgram, "uLights" );
		locAnimStaticCount = glGetUniformLocation( animProgram, "uCount" );
		locAnimPrevLights  = glGetUniformLocation( animProgram, "uPrevLights" );
		locAnimPrevCount   = glGetUniformLocation( animProgram, "uPrevCount" );
		locAnimSoft        = glGetUniformLocation( animProgram, "uSoft" );
		locAnimDither      = glGetUniformLocation( animProgram, "uDither" );
		locAnimFragOffset  = glGetUniformLocation( animProgram, "uFragOffset" );
	}
	if( !animSumProgram && !animSumFailed )
	{
		// neobvezno: brez njega animacija ostane enoprehodna (tudi pri povecavi)
		animSumProgram = LinkProgram( kVertexShader, kAnimSumFragmentShader, 4 );
		if( !animSumProgram )
		{
			animSumFailed = true;
			FFGLLog::LogToHost( "Planet6 LightPassMixer: two-pass animation shader failed, animated loops draw in one pass" );
		}
		else
		{
			locSumAnimLights      = glGetUniformLocation( animSumProgram, "uAnimLights" );
			locSumAnimCount       = glGetUniformLocation( animSumProgram, "uAnimCount" );
			locSumAnimStatic      = glGetUniformLocation( animSumProgram, "uLights" );
			locSumAnimStaticCount = glGetUniformLocation( animSumProgram, "uCount" );
			locSumAnimPrevLights  = glGetUniformLocation( animSumProgram, "uPrevLights" );
			locSumAnimPrevCount   = glGetUniformLocation( animSumProgram, "uPrevCount" );
		}
	}
	for( GLuint prog : { animProgram, animSumProgram } )
	{
		if( !prog )
			continue;
		glUseProgram( prog );
		glUniform1i( glGetUniformLocation( prog, "uPasses" ), 0 );
		glUniform1i( glGetUniformLocation( prog, "uPrev" ), 1 );
		glUniform1i( glGetUniformLocation( prog, "uAtlasY" ), 2 );
		glUniform1i( glGetUniformLocation( prog, "uAtlasC" ), 3 );
		glUniform4fv( glGetUniformLocation( prog, "uLayerCurve" ), kMaxLayers, curve.data() );
		glUniform4fv( glGetUniformLocation( prog, "uLayerRatio" ), kMaxLayers, ratio.data() );
		glUniform4fv( glGetUniformLocation( prog, "uRectBox" ), n, box.data() );
		glUniform4fv( glGetUniformLocation( prog, "uRectXf" ), n, xf.data() );
		glUniform4fv( glGetUniformLocation( prog, "uRectOff" ), n, off.data() );
		glUniform2f( glGetUniformLocation( prog, "uPackSize" ), (float)scene->width, (float)scene->height );
		glUniform1f( glGetUniformLocation( prog, "uChromaScale" ), li.chroma == 420 ? 0.5f : 1.0f );
		glUniform1f( glGetUniformLocation( prog, "uDeadZone" ), li.deadZone );
	}
	glUseProgram( 0 );
	return true;
}

// Toplo (izven PERF-HOT): GL stanje hosta, ki ga dvoprehodno mesanje potrebuje, da je slika enaka kot
// v enem prehodu. Klic samo, ko bi dvoprehodno sicer slo (kompozicija dovolj vecja, dovolj prizganih
// passov, frame res rise), zato v ostalih primerih ni nobene poizvedbe. 1. prehod rise v NAS FBO, a
// s hostovim stanjem; zanj so pomembni:
//  - blend in logic op: vsota bi se zmesala s staro vsebino vmesne teksture (enoprehodno se zmesa s
//    ciljem hosta, kar 2. prehod ohrani, ce sta izklopljena v 1. prehodu; vklapljati jih ne zelimo);
//  - scissor: box je v koordinatah hosta, v vmesni teksturi bi odrezal napacen del vsote;
//  - maska barv: zamaskirani kanali vmesne teksture bi ostali od prejsnjega frame-a.
// Depth in stencil test nista pomembna (nas FBO nima depth/stencil priklopa, testa vedno uspeta),
// rasterizer discard tudi ne (oba nacina takrat ne narisata nicesar). Velikosti priklopa hosta ne
// potrebujemo. Vrnemo tudi vezan FBO in viewport hosta, kamor se 2. prehod vrne. Pet poizvedb, brez
// glGetError (ta bi pobral tudi napako, ki jo je pustil host).
bool LightPassMixer::HostStateAllowsTwoPass( OutputTarget& out )
{
	GLint fbo = 0, vp[ 4 ] = { 0, 0, 0, 0 };
	GLboolean mask[ 4 ] = { GL_FALSE, GL_FALSE, GL_FALSE, GL_FALSE };
	glGetIntegerv( GL_DRAW_FRAMEBUFFER_BINDING, &fbo );
	glGetIntegerv( GL_VIEWPORT, vp );
	glGetBooleanv( GL_COLOR_WRITEMASK, mask );
	out.fbo = (GLuint)fbo;
	out.x   = vp[ 0 ];
	out.y   = vp[ 1 ];
	out.w   = vp[ 2 ];
	out.h   = vp[ 3 ];
	return mask[ 0 ] && mask[ 1 ] && mask[ 2 ] && mask[ 3 ] && !glIsEnabled( GL_BLEND ) && !glIsEnabled( GL_SCISSOR_TEST ) &&
		   !glIsEnabled( GL_COLOR_LOGIC_OP );
}

// Toplo (vsak frame, samo primerjave): ali ta frame mesamo dvoprehodno. Pogoji: kompozicija je dovolj
// vecja od paketa in prizganih passov je dovolj (TwoPassPays), frame res rise (ne samo kopija
// predpomnilnika), stanje hosta je privzeto, stara scena med pretapljanjem je enako velika. Vmesno
// teksturo alocira ob prvi rabi (hladno) in jo sprosti takoj, ko geometrija ne ustreza vec (druga scena
// ali velikost), oziroma po kMixIdleSec brez rabe (miren look, premalo prizganih passov). Preverja se
// samo, ko klip rise: klip, ki ne rise vec, obdrzi referenco, dokler spet ne rise ali do DeInitGL.
bool LightPassMixer::UpdateMixTarget( bool drawNow, int count, int prevCount, double nowSec, OutputTarget& out, bool anim )
{
	const int mode         = g_testTwoPass.load( std::memory_order_relaxed );
	const long long outPx  = (long long)currentViewport.width * (long long)currentViewport.height;
	const long long packPx = scene ? (long long)scene->width * (long long)scene->height : 0;
	const bool fits        = scene && mode != 0 && outPx > packPx && !( scene->width == mixFailW && scene->height == mixFailH );
	const int lit          = count + prevCount;
	// poceni pogoji najprej, GL poizvedbe (HostStateAllowsTwoPass) zadnje
	// animiran izris: dvoprehodno, ko ima izhod vsaj 1,5-krat vec pikslov od paketa (pri skoraj enaki velikosti dodaten
	// prehod in vmesna tekstura nista smiselna); staticen: prag TwoPassPays
	const bool use = fits && drawNow && ( anim ? outPx * 2 >= packPx * 3 : ( mode == 1 ? lit > 0 : TwoPassPays( outPx, packPx, lit ) ) ) &&
					 ( prevCount == 0 || ( prevScene->width == scene->width && prevScene->height == scene->height ) ) &&
					 HostStateAllowsTwoPass( out );
	if( use )
	{
		if( !mix || mix->w != scene->width || mix->h != scene->height )
		{
			ReleaseMix( mix );// hladno: prva raba ali nova velikost paketa
			mix = AcquireMix( scene->width, scene->height );
			if( !mix )
			{
				mixFailW = scene->width;// ne poskusamo vsak frame znova; enoprehodno je enaka slika
				mixFailH = scene->height;
				FFGLLog::LogToHost( "Planet6 LightPassMixer: two-pass buffer allocation failed, mixing in one pass" );
				return false;
			}
		}
		mixLastUse = nowSec;
		return true;
	}
	if( mix && ( !fits || mix->w != scene->width || mix->h != scene->height || nowSec - mixLastUse > kMixIdleSec ) )
	{
		ReleaseMix( mix );// hladno
		mix = nullptr;
	}
	return false;
}

// ------------------------------------------------------------------ setterji (MIDI/OSC nit)
// Nikoli ne vracamo FF_FAIL: SDK bi ob tem tiho izbrisal instanco.

FFResult LightPassMixer::SetFloatParameter( unsigned int index, float value )
{
	if( index >= kNumParams || index == P_SCENE || !std::isfinite( value ) )
		return FF_SUCCESS;
	values[ index ].store( value, std::memory_order_relaxed );
	return FF_SUCCESS;
}

float LightPassMixer::GetFloatParameter( unsigned int index )
{
	return index < kNumParams ? V( index ) : 0.0f;
}

FFResult LightPassMixer::SetTextParameter( unsigned int index, const char* value )
{
	if( index != P_SCENE )
		return FF_SUCCESS;
	std::lock_guard< std::mutex > lock( pathMutex );
	const std::string v = value ? value : "";
	// Ista pot nalozi znova, ce prejsnje nalaganje ni uspelo (npr. disk ni bil priklopljen) ali
	// je datoteka na disku nova (ponoven izvoz iz Blenderja). Sicer nic (Arena isto pot poslje veckrat).
	const bool reload = v == pendingPath && !v.empty() &&
						( loadFailed.load() || lpm::SceneCache::FileSignature( v ) != loadedSig.load() );
	if( v != pendingPath || reload )
	{
		pendingPath = v;
		sceneDirty.store( true );
	}
	return FF_SUCCESS;
}

char* LightPassMixer::GetTextParameter( unsigned int index )
{
	static thread_local char scenePathOut[ 1024 ];// na nit, kot pri GetParameterDisplay
	std::lock_guard< std::mutex > lock( pathMutex );
	if( index != P_SCENE )
	{
		scenePathOut[ 0 ] = 0;
		return scenePathOut;
	}
	std::strncpy( scenePathOut, pendingPath.c_str(), sizeof( scenePathOut ) - 1 );
	scenePathOut[ sizeof( scenePathOut ) - 1 ] = 0;
	return scenePathOut;
}

void LightPassMixer::SetBeatInfo( float newBpm, float newBarPhase )
{
	CFFGLPlugin::SetBeatInfo( newBpm, newBarPhase );
	beatInfoSeen.store( true, std::memory_order_relaxed );
}

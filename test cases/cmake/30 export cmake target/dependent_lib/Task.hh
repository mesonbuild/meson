#pragma once

//'-DMESON_TASK_WINDOWS', '-DMESON_TASK_SHARED', '-DMESON_TASK_EXPORTS'

#ifdef MESON_TASK_SHARED
	#ifdef MESON_TASK_WINDOWS
		#ifdef MESON_TASK_EXPORTS
			/* We are building this library */
			#define MESON_TASK_API __declspec(dllexport)
		#else
			/* We are using this library */
			#define MESON_TASK_API __declspec(dllimport)
		#endif
    #else
        #define MESON_TASK_API
	#endif
#else
    #define MESON_TASK_API
#endif

namespace MesonCmake
{
    class MESON_TASK_API Task
    {
    public:
        static void TaskMethod();
    };
}